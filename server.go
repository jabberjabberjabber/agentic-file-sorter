package main

import (
	"archive/zip"
	"bufio"
	"context"
	"crypto/sha256"
	"embed"
	"encoding/hex"
	"fmt"
	"io"
	"io/fs"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"time"
)

// The file-sorter MCP server is Python, run by uv. Its source is embedded in
// this executable and unpacked to %LOCALAPPDATA%\Slopticopter\server\<hash>;
// uv brings Python and the packages the first time it runs. xberg and
// exiftool are pinned downloads, checked against the hashes below; uv is used
// from PATH if present, else downloaded the same way.

//go:embed MCP/pyproject.toml MCP/uv.lock MCP/README.md MCP/prompts/AGENTS.md MCP/scripts/*.py MCP/src/agentic_file_sorter/*.py
var serverFS embed.FS

type pinned struct {
	Name, Version, Exe, URL, SHA256 string
	Rename                          map[string]string
	License                         string
}

var pinnedTools = []pinned{
	{Name: "uv", Version: "0.11.27", Exe: "uv.exe",
		URL:     "https://github.com/astral-sh/uv/releases/download/0.11.27/uv-x86_64-pc-windows-msvc.zip",
		SHA256:  "b7e32288ce0e289dbe94d2cac7adbb008f74f0e038542a2d9969dd50eb7056ee",
		License: "MIT or Apache-2.0"},
	// The no-gpl-lgpl build: the default one adds LGPL HEIF decoders.
	{Name: "xberg", Version: "1.5.5", Exe: "xberg.exe",
		URL:     "https://github.com/xberg-io/xberg/releases/download/v1.5.5/xberg-cli-x86_64-pc-windows-msvc-no-gpl-lgpl.zip",
		SHA256:  "57758ebe21fc185fb944cb7e8330aa853dbd77aad64251326a710dd031d15caa",
		License: "MIT"},
	{Name: "exiftool", Version: "13.65", Exe: "exiftool.exe",
		URL:     "https://downloads.sourceforge.net/project/exiftool/exiftool-13.65_64.zip",
		SHA256:  "3ed377e69485924abd624b5d6ecbe568d628e0471351d8f1cde5af77e2075dce",
		Rename:  map[string]string{"exiftool(-k).exe": "exiftool.exe"},
		License: "Perl (Artistic or GPL)"},
}

type ServerProc struct {
	tree     string
	dir      string
	settings Settings
	hub      *Hub

	mu      sync.Mutex
	client  *MCPClient
	project string
	tools   map[string]string
	inv     *Inventory // the scan the GUI uses; ingested if the index is new
}

func newServerProc(tree string, s Settings, hub *Hub) *ServerProc {
	return &ServerProc{tree: filepath.Clean(tree), dir: treeDir(tree), settings: s, hub: hub}
}

func (s *ServerProc) Client() *MCPClient {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.client
}

func (s *ServerProc) Dir() string {
	if p, err := s.projectDir(); err == nil {
		return p
	}
	return ""
}

func (s *ServerProc) say(text string) {
	s.hub.Publish("setup", map[string]any{"text": text})
}

// serverCmd runs the server's entry point through Python directly; uv's
// console-script launcher can fail on substituted or RAM drives.
func (s *ServerProc) serverCmd(proj string, args ...string) []string {
	return append([]string{s.tools["uv"], "run", "--project", proj, "python", "-c",
		"from agentic_file_sorter.server import main; main()"}, args...)
}

func (s *ServerProc) dbPath() string { return filepath.Join(s.dir, "file_index.duckdb") }

func (s *ServerProc) env() []string {
	return []string{
		"FIDX_DB=" + s.dbPath(),
		"FIDX_SOURCE_ROOT=" + s.tree,
		"FIDX_EXIFTOOL=" + s.tools["exiftool"],
		"FIDX_XBERG=" + s.tools["xberg"],
		"FIDX_ES=es-not-used.exe", // the inventory is ingested before the server starts
		"FIDX_VISION_URL=" + normalizeBaseURL(s.settings.BaseURL),
		"FIDX_VISION_MODEL=" + s.settings.Model,
		"FIDX_VISION_KEY=" + s.settings.APIKey,
		"FIDX_KEYWORD_ALGO=yake",
		"FIDX_EMBED_PRESET=balanced",
		"FIDX_BUDGET_EXTRACT=10000",
		"FIDX_UI=1",
		"PYTHONUTF8=1",
		"UV_NO_PROGRESS=1",
		"UV_LINK_MODE=copy",
	}
}

// Start brings the server up: tools present, inventory ingested, handshake done.
func (s *ServerProc) Start(ctx context.Context) error {
	s.mu.Lock()
	if s.client != nil {
		s.client.Close()
		s.client = nil
	}
	s.mu.Unlock()
	if s.tools == nil {
		t, err := ensureTools(ctx, s.settings, s.say)
		if err != nil {
			return err
		}
		s.tools = t
	}
	proj, err := s.projectDir()
	if err != nil {
		return err
	}
	logf, _ := os.OpenFile(filepath.Join(s.dir, "server.log"), os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o644)
	if _, err := os.Stat(s.dbPath()); err != nil {
		if err := s.ingest(ctx, proj, logf); err != nil {
			return err
		}
	}
	s.say("Starting the file-sorter server.")
	c, err := startMCP(ctx, "file-sorter",
		s.serverCmd(proj), s.dir, s.env(), logf)
	if err != nil {
		return err
	}
	s.mu.Lock()
	s.client = c
	s.mu.Unlock()
	s.say("")
	return nil
}

func (s *ServerProc) ingest(ctx context.Context, proj string, logf io.Writer) error {
	inv := s.inv
	if inv == nil {
		var err error
		inv, err = scanTree(s.tree, func(n int) { s.say(fmt.Sprintf("Listing files: %s", commas(n))) })
		if err != nil {
			return err
		}
	}
	csvPath := filepath.Join(s.dir, "inventory.csv")
	if err := inv.WriteCSV(csvPath); err != nil {
		return err
	}
	s.say(fmt.Sprintf("Indexing %s files (the first time also installs Python packages).", commas(len(inv.Files))))
	argv := s.serverCmd(proj, "ingest", csvPath)
	cmd := exec.CommandContext(ctx, argv[0], argv[1:]...)
	cmd.Dir = s.dir
	cmd.Env = append(os.Environ(), s.env()...)
	hideWindow(cmd)
	out, err := cmd.CombinedOutput()
	if logf != nil {
		logf.Write(out)
	}
	if err != nil {
		os.Remove(s.dbPath())
		return fmt.Errorf("indexing failed: %v: %s", err, short(lastLines(string(out), 6), 800))
	}
	return nil
}

func lastLines(s string, n int) string {
	lines := strings.Split(strings.TrimSpace(s), "\n")
	if len(lines) > n {
		lines = lines[len(lines)-n:]
	}
	return strings.Join(lines, "\n")
}

// projectDir is the server checkout to run: the developer override, or the
// embedded copy unpacked under a hash of its contents.
func (s *ServerProc) projectDir() (string, error) {
	if s.settings.ServerProject != "" {
		return s.settings.ServerProject, nil
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.project != "" {
		return s.project, nil
	}
	h := sha256.New()
	fs.WalkDir(serverFS, "MCP", func(p string, d fs.DirEntry, err error) error {
		if err == nil && !d.IsDir() {
			b, _ := serverFS.ReadFile(p)
			h.Write([]byte(p))
			h.Write(b)
		}
		return nil
	})
	dest := filepath.Join(dataDir(), "server", hex.EncodeToString(h.Sum(nil))[:12])
	if _, err := os.Stat(filepath.Join(dest, ".complete")); err != nil {
		err := fs.WalkDir(serverFS, "MCP", func(p string, d fs.DirEntry, err error) error {
			if err != nil || d.IsDir() {
				return err
			}
			b, err := serverFS.ReadFile(p)
			if err != nil {
				return err
			}
			out := filepath.Join(dest, filepath.FromSlash(strings.TrimPrefix(p, "MCP/")))
			os.MkdirAll(filepath.Dir(out), 0o755)
			return os.WriteFile(out, b, 0o644)
		})
		if err != nil {
			return "", err
		}
		os.WriteFile(filepath.Join(dest, ".complete"), nil, 0o644)
	}
	s.project = dest
	return dest, nil
}

func (s *ServerProc) Close() {
	s.mu.Lock()
	c := s.client
	s.client = nil
	s.mu.Unlock()
	if c != nil {
		c.Close()
	}
}

// ------------------------------------------------------------------ tools

func ensureTools(ctx context.Context, st Settings, say func(string)) (map[string]string, error) {
	over := map[string]string{"uv": st.UV, "xberg": st.Xberg, "exiftool": st.Exiftool}
	out := map[string]string{}
	for _, t := range pinnedTools {
		if p := over[t.Name]; p != "" {
			out[t.Name] = p
			continue
		}
		bundled := filepath.Join(binDir(), t.Name, t.Exe)
		if _, err := os.Stat(bundled); err == nil {
			out[t.Name] = bundled
			continue
		}
		if p, err := exec.LookPath(t.Exe); err == nil {
			out[t.Name] = p
			continue
		}
		p, err := fetchTool(ctx, t, say)
		if err != nil {
			return nil, err
		}
		out[t.Name] = p
	}
	return out, nil
}

func fetchTool(ctx context.Context, t pinned, say func(string)) (string, error) {
	tmp, err := os.MkdirTemp("", "slopticopter-")
	if err != nil {
		return "", err
	}
	defer os.RemoveAll(tmp)
	req, _ := http.NewRequestWithContext(ctx, "GET", t.URL, nil)
	req.Header.Set("User-Agent", "Slopticopter")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		return "", fmt.Errorf("downloading %s: %w", t.Name, err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		return "", fmt.Errorf("downloading %s: HTTP %d", t.Name, resp.StatusCode)
	}
	zpath := filepath.Join(tmp, "download.zip")
	f, err := os.Create(zpath)
	if err != nil {
		return "", err
	}
	h := sha256.New()
	var got int64
	last := time.Now()
	buf := make([]byte, 1<<20)
	for {
		n, rerr := resp.Body.Read(buf)
		if n > 0 {
			f.Write(buf[:n])
			h.Write(buf[:n])
			got += int64(n)
			if time.Since(last) > 300*time.Millisecond {
				if resp.ContentLength > 0 {
					say(fmt.Sprintf("Downloading %s %s: %d%%", t.Name, t.Version, 100*got/resp.ContentLength))
				} else {
					say(fmt.Sprintf("Downloading %s %s: %s", t.Name, t.Version, human(got)))
				}
				last = time.Now()
			}
		}
		if rerr == io.EOF {
			break
		}
		if rerr != nil {
			f.Close()
			return "", fmt.Errorf("downloading %s: %w", t.Name, rerr)
		}
	}
	f.Close()
	if hex.EncodeToString(h.Sum(nil)) != t.SHA256 {
		return "", fmt.Errorf("%s: the download does not match the pinned hash; not installed", t.Name)
	}
	x := filepath.Join(tmp, "x")
	if err := unzip(zpath, x); err != nil {
		return "", fmt.Errorf("%s: %w", t.Name, err)
	}
	src := x
	if ents, _ := os.ReadDir(x); len(ents) == 1 && ents[0].IsDir() {
		src = filepath.Join(x, ents[0].Name())
	}
	for old, nw := range t.Rename {
		os.Rename(filepath.Join(src, old), filepath.Join(src, nw))
	}
	dest := filepath.Join(binDir(), t.Name)
	os.RemoveAll(dest)
	os.MkdirAll(binDir(), 0o755)
	if err := os.Rename(src, dest); err != nil {
		return "", err
	}
	say(fmt.Sprintf("%s %s installed.", t.Name, t.Version))
	return filepath.Join(dest, t.Exe), nil
}

func unzip(zpath, dest string) error {
	zr, err := zip.OpenReader(zpath)
	if err != nil {
		return err
	}
	defer zr.Close()
	root, _ := filepath.Abs(dest)
	for _, zf := range zr.File {
		out := filepath.Join(root, filepath.FromSlash(zf.Name))
		if !strings.HasPrefix(out, root+string(os.PathSeparator)) {
			return fmt.Errorf("unsafe path in archive: %s", zf.Name)
		}
		if zf.FileInfo().IsDir() {
			os.MkdirAll(out, 0o755)
			continue
		}
		os.MkdirAll(filepath.Dir(out), 0o755)
		r, err := zf.Open()
		if err != nil {
			return err
		}
		w, err := os.Create(out)
		if err != nil {
			r.Close()
			return err
		}
		_, err = io.Copy(w, r)
		r.Close()
		w.Close()
		if err != nil {
			return err
		}
	}
	return nil
}

func human(n int64) string {
	f := float64(n)
	for _, u := range []string{"B", "KB", "MB", "GB", "TB"} {
		if f < 1024 || u == "TB" {
			if u == "B" {
				return fmt.Sprintf("%d B", n)
			}
			return fmt.Sprintf("%.1f %s", f, u)
		}
		f /= 1024
	}
	return ""
}

// runMirror exports the plan and runs the server's mirror builder, passing
// its output line by line to say.
func (s *ServerProc) runMirror(ctx context.Context, dest string, apply, verify bool, say func(string)) error {
	c := s.Client()
	if c == nil {
		return fmt.Errorf("the tool server is not running")
	}
	plan := filepath.Join(s.dir, "plan.csv")
	if _, err := c.Call(ctx, "ui_export", map[string]any{"out_path": plan}); err != nil {
		return err
	}
	proj, _ := s.projectDir()
	args := []string{"run", "--project", proj, "python", filepath.Join(proj, "scripts", "build_mirror.py"),
		s.tree, "--plan", plan, "--dest", dest}
	if apply {
		args = append(args, "--apply")
	}
	if verify {
		args = append(args, "--verify")
	}
	cmd := exec.CommandContext(ctx, s.tools["uv"], args...)
	cmd.Dir = s.dir
	cmd.Env = append(os.Environ(), s.env()...)
	hideWindow(cmd)
	pr, pw := io.Pipe()
	cmd.Stdout, cmd.Stderr = pw, pw
	if err := cmd.Start(); err != nil {
		return err
	}
	go func() { cmd.Wait(); pw.Close() }()
	sc := bufio.NewScanner(pr)
	sc.Buffer(make([]byte, 1<<16), 1<<20)
	sc.Split(func(data []byte, atEOF bool) (int, []byte, error) {
		// Lines end in \n, \r\n, or a bare \r (the progress line rewriting itself).
		for i, b := range data {
			if b == '\n' {
				return i + 1, data[:i], nil
			}
			if b == '\r' {
				if i+1 == len(data) && !atEOF {
					return 0, nil, nil // is a \n next?
				}
				if i+1 < len(data) && data[i+1] == '\n' {
					return i + 2, data[:i], nil
				}
				return i + 1, data[:i], nil
			}
		}
		if atEOF && len(data) > 0 {
			return len(data), data, nil
		}
		return 0, nil, nil
	})
	for sc.Scan() {
		say(sc.Text())
	}
	if cmd.ProcessState != nil && !cmd.ProcessState.Success() {
		return fmt.Errorf("the mirror builder stopped: %s", cmd.ProcessState)
	}
	return nil
}
