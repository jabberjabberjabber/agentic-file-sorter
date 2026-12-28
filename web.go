package main

import (
	"bufio"
	"context"
	"embed"
	"encoding/json"
	"fmt"
	"io/fs"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

//go:embed web
var webFS embed.FS

// ------------------------------------------------------------------- hub

// Hub fans events out to every open window as server-sent events.
type Hub struct {
	mu      sync.Mutex
	subs    map[chan []byte]bool
	lastSub time.Time
	ever    bool
}

func newHub() *Hub { return &Hub{subs: map[chan []byte]bool{}, lastSub: time.Now()} }

func (h *Hub) Publish(kind string, data any) {
	b, err := json.Marshal(map[string]any{"kind": kind, "data": data})
	if err != nil {
		return
	}
	h.mu.Lock()
	defer h.mu.Unlock()
	for ch := range h.subs {
		select {
		case ch <- b:
		default: // a window that can't keep up misses deltas, not state: it reloads on reconnect
		}
	}
}

func (h *Hub) subscribe() chan []byte {
	ch := make(chan []byte, 4096)
	h.mu.Lock()
	h.subs[ch] = true
	h.ever = true
	h.mu.Unlock()
	return ch
}

func (h *Hub) unsubscribe(ch chan []byte) {
	h.mu.Lock()
	delete(h.subs, ch)
	h.lastSub = time.Now()
	h.mu.Unlock()
}

// idle reports how long no window has been open.
func (h *Hub) idle() time.Duration {
	h.mu.Lock()
	defer h.mu.Unlock()
	if len(h.subs) > 0 || (!h.ever && time.Since(h.lastSub) < 90*time.Second) {
		return 0 // open, or the first window is still starting
	}
	return time.Since(h.lastSub)
}

// ------------------------------------------------------------------- app

type App struct {
	hub      *Hub
	ctx      context.Context
	mu       sync.Mutex
	settings Settings
	tree     string
	inv      *Inventory
	server   *ServerProc
	agent    *Agent
	cancel   context.CancelFunc
	setup    string
	mirrorMu sync.Mutex
	quit     chan struct{}
}

func (app *App) cur() (*Agent, *ServerProc, *Inventory) {
	app.mu.Lock()
	defer app.mu.Unlock()
	return app.agent, app.server, app.inv
}

// open switches to a tree: scans it, starts its server, loads its session.
func (app *App) open(tree string) error {
	tree = filepath.Clean(tree)
	st, err := os.Stat(tree)
	if err != nil || !st.IsDir() {
		return fmt.Errorf("not a folder: %s", tree)
	}
	app.close()
	app.mu.Lock()
	app.settings.LastTree = tree
	app.settings.save()
	s := app.settings
	ctx, cancel := context.WithCancel(app.ctx)
	app.tree, app.cancel, app.inv, app.agent, app.server = tree, cancel, nil, nil, nil
	app.mu.Unlock()
	app.hub.Publish("opening", map[string]any{"tree": tree})

	go func() {
		say := func(t string) {
			app.mu.Lock()
			app.setup = t
			app.mu.Unlock()
			app.hub.Publish("setup", map[string]any{"text": t})
		}
		t0 := time.Now()
		inv, err := scanTree(tree, func(n int) { say(fmt.Sprintf("Listing files: %s", commas(n))) })
		if err != nil {
			say("Can't read that folder: " + err.Error())
			return
		}
		say(fmt.Sprintf("Listed %s files in %s folders (%.1f s).", commas(len(inv.Files)), commas(len(inv.Dirs)), time.Since(t0).Seconds()))
		srv := newServerProc(tree, s, app.hub)
		srv.inv = inv
		ag := newAgent(tree, s, app.hub, inv, srv)
		app.mu.Lock()
		if app.tree != tree {
			app.mu.Unlock()
			return
		}
		app.inv, app.server, app.agent = inv, srv, ag
		app.mu.Unlock()
		app.hub.Publish("opened", map[string]any{"tree": tree})
		if err := srv.Start(ctx); err != nil {
			say("The tool server didn't start: " + err.Error())
		} else {
			say("")
		}
		ag.Run(ctx)
	}()
	return nil
}

func (app *App) close() {
	app.mu.Lock()
	ag, srv, cancel := app.agent, app.server, app.cancel
	app.agent, app.server, app.cancel = nil, nil, nil
	app.mu.Unlock()
	if ag != nil {
		ag.Stop()
		ag.save()
	}
	if cancel != nil {
		cancel()
	}
	if srv != nil {
		srv.Close()
	}
}

// ------------------------------------------------------------------- http

func (app *App) routes() http.Handler {
	mux := http.NewServeMux()
	sub, _ := fs.Sub(webFS, "web")
	files := http.FileServer(http.FS(sub))
	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-cache") // embedded files have no dates; always revalidate
		files.ServeHTTP(w, r)
	})
	mux.HandleFunc("/api/ping", func(w http.ResponseWriter, r *http.Request) { w.Write([]byte("slopticopter")) })
	mux.HandleFunc("/api/events", app.events)
	mux.HandleFunc("/api/state", app.state)
	mux.HandleFunc("/api/inventory", app.inventory)
	mux.HandleFunc("/api/plan", app.planView)
	mux.HandleFunc("/api/transcript", app.transcript)
	mux.HandleFunc("/api/folder", app.folder)
	mux.HandleFunc("/api/models", app.models)
	mux.HandleFunc("/api/browse", app.browse)
	mux.HandleFunc("/api/reveal", app.reveal)
	mux.HandleFunc("/api/quit", func(w http.ResponseWriter, r *http.Request) {
		writeJSON(w, map[string]any{"ok": true})
		go func() { time.Sleep(200 * time.Millisecond); close(app.quit) }()
	})
	mux.HandleFunc("/api/open", func(w http.ResponseWriter, r *http.Request) {
		var in struct{ Tree string }
		json.NewDecoder(r.Body).Decode(&in)
		if err := app.open(in.Tree); err != nil {
			httpErr(w, err)
			return
		}
		writeJSON(w, map[string]any{"ok": true})
	})
	act := func(f func(a *Agent, in map[string]string)) http.HandlerFunc {
		return func(w http.ResponseWriter, r *http.Request) {
			in := map[string]string{}
			json.NewDecoder(r.Body).Decode(&in)
			ag, _, _ := app.cur()
			if ag == nil {
				httpErr(w, fmt.Errorf("no folder is open yet"))
				return
			}
			f(ag, in)
			writeJSON(w, map[string]any{"ok": true})
		}
	}
	mux.HandleFunc("/api/start", act(func(a *Agent, in map[string]string) { a.Start(in["notes"]) }))
	mux.HandleFunc("/api/pause", act(func(a *Agent, in map[string]string) { a.Pause() }))
	mux.HandleFunc("/api/resume", act(func(a *Agent, in map[string]string) { a.Resume() }))
	mux.HandleFunc("/api/send", act(func(a *Agent, in map[string]string) { a.Send(in["text"]) }))
	mux.HandleFunc("/api/prompt", app.prompt)
	mux.HandleFunc("/api/findability", func(w http.ResponseWriter, r *http.Request) {
		ag, _, _ := app.cur()
		w.Header().Set("Content-Type", "application/json")
		if ag == nil {
			w.Write([]byte("{}"))
			return
		}
		ag.mu.Lock()
		f := ag.findability
		ag.mu.Unlock()
		if len(f) == 0 {
			f = json.RawMessage("{}")
		}
		w.Write(f)
	})
	mux.HandleFunc("/api/settings", app.saveSettings)
	mux.HandleFunc("/api/mirror", app.mirror)
	return mux
}

func writeJSON(w http.ResponseWriter, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	json.NewEncoder(w).Encode(v)
}

func httpErr(w http.ResponseWriter, err error) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(400)
	json.NewEncoder(w).Encode(map[string]any{"error": err.Error()})
}

func (app *App) events(w http.ResponseWriter, r *http.Request) {
	fl, ok := w.(http.Flusher)
	if !ok {
		http.Error(w, "no streaming", 500)
		return
	}
	w.Header().Set("Content-Type", "text/event-stream")
	w.Header().Set("Cache-Control", "no-store")
	ch := app.hub.subscribe()
	defer app.hub.unsubscribe(ch)
	fmt.Fprint(w, ": hello\n\n")
	fl.Flush()
	tick := time.NewTicker(15 * time.Second)
	defer tick.Stop()
	for {
		select {
		case b := <-ch:
			w.Write([]byte("data: "))
			w.Write(b)
			w.Write([]byte("\n\n"))
			// Batch whatever else is waiting into the same flush.
		drain:
			for n := 0; n < 256; n++ {
				select {
				case b := <-ch:
					w.Write([]byte("data: "))
					w.Write(b)
					w.Write([]byte("\n\n"))
				default:
					break drain
				}
			}
			fl.Flush()
		case <-tick.C:
			fmt.Fprint(w, ": keep-alive\n\n")
			fl.Flush()
		case <-r.Context().Done():
			return
		}
	}
}

func (app *App) state(w http.ResponseWriter, r *http.Request) {
	app.mu.Lock()
	s := app.settings
	out := map[string]any{"tree": app.tree, "setup": app.setup, "version": version,
		"settings": s, "config_dir": configDir(), "data_dir": dataDir()}
	ag := app.agent
	app.mu.Unlock()
	out["known"] = knownTrees()
	if ag != nil {
		ag.mu.Lock()
		out["state"], out["detail"] = ag.state, ag.detail
		out["stats"] = ag.stats
		out["model"], out["window"] = ag.model, ag.window
		out["asking"] = ag.asking
		out["notes"] = ag.notes
		out["inbox"] = ag.inbox
		out["started"] = ag.started
		out["estimate"] = ag.lastEst
		out["cwd"] = ag.cwd
		out["state_dir"] = ag.dir
		ag.mu.Unlock()
		used, exact := ag.used()
		out["used"], out["used_exact"] = used, exact
	}
	writeJSON(w, out)
}

func knownTrees() []map[string]any {
	var out []map[string]any
	ents, _ := os.ReadDir(filepath.Join(dataDir(), "trees"))
	for _, e := range ents {
		d := filepath.Join(dataDir(), "trees", e.Name())
		b, err := os.ReadFile(filepath.Join(d, "root.txt"))
		if err != nil {
			continue
		}
		st, err := os.Stat(filepath.Join(d, "conversation.json"))
		if err != nil {
			continue
		}
		out = append(out, map[string]any{"tree": string(b), "modified": st.ModTime()})
	}
	sort.Slice(out, func(i, j int) bool {
		return out[i]["modified"].(time.Time).After(out[j]["modified"].(time.Time))
	})
	return out
}

func (app *App) inventory(w http.ResponseWriter, r *http.Request) {
	_, _, inv := app.cur()
	if inv == nil {
		writeJSON(w, map[string]any{"dirs": []any{}})
		return
	}
	// [parent, name, files here, bytes here, files below, bytes below]
	dirs := make([][]any, len(inv.Dirs))
	exts := make([]map[string]int, len(inv.Dirs))
	for _, f := range inv.Files {
		if exts[f.Dir] == nil {
			exts[f.Dir] = map[string]int{}
		}
		e := strings.ToLower(strings.TrimPrefix(filepath.Ext(f.Name), "."))
		exts[f.Dir][e]++
	}
	for i, d := range inv.Dirs {
		dirs[i] = []any{d.Parent, d.Name, d.Files, d.Bytes, d.TotFiles, d.TotBytes, topExts(exts[i], 4)}
	}
	writeJSON(w, map[string]any{"root": inv.Root, "dirs": dirs, "files": len(inv.Files)})
}

func topExts(m map[string]int, n int) string {
	type kv struct {
		k string
		v int
	}
	var l []kv
	for k, v := range m {
		l = append(l, kv{k, v})
	}
	sort.Slice(l, func(i, j int) bool { return l[i].v > l[j].v || (l[i].v == l[j].v && l[i].k < l[j].k) })
	var parts []string
	for i, e := range l {
		if i == n {
			break
		}
		k := e.k
		if k == "" {
			k = "(none)"
		}
		parts = append(parts, fmt.Sprintf("%s %d", k, e.v))
	}
	return strings.Join(parts, ", ")
}

func (app *App) planView(w http.ResponseWriter, r *http.Request) {
	ag, _, _ := app.cur()
	if ag == nil {
		writeJSON(w, map[string]any{})
		return
	}
	ag.mu.Lock()
	p := ag.plan
	ag.mu.Unlock()
	if p == nil {
		writeJSON(w, map[string]any{})
		return
	}
	writeJSON(w, p)
}

func (app *App) transcript(w http.ResponseWriter, r *http.Request) {
	ag, _, _ := app.cur()
	w.Header().Set("Content-Type", "application/json")
	if ag == nil {
		w.Write([]byte("[]"))
		return
	}
	f, err := os.Open(filepath.Join(ag.dir, "events.jsonl"))
	if err != nil {
		w.Write([]byte("[]"))
		return
	}
	defer f.Close()
	sc := bufio.NewScanner(f)
	sc.Buffer(make([]byte, 1<<20), 64<<20)
	w.Write([]byte("["))
	first := true
	for sc.Scan() {
		line := sc.Bytes()
		if len(line) == 0 || !json.Valid(line) {
			continue
		}
		if !first {
			w.Write([]byte(","))
		}
		first = false
		w.Write(line)
	}
	w.Write([]byte("]"))
}

func (app *App) folder(w http.ResponseWriter, r *http.Request) {
	ag, srv, inv := app.cur()
	id, _ := strconv.Atoi(r.URL.Query().Get("id"))
	if ag == nil || inv == nil || id < 0 || id >= len(inv.Dirs) {
		httpErr(w, fmt.Errorf("no such folder"))
		return
	}
	d := inv.Dirs[id]
	out := map[string]any{"path": filepath.FromSlash(d.Path)}
	// Loose files: names, sizes, dates (the first 200).
	var files [][]any
	for _, f := range inv.Files {
		if f.Dir == id {
			files = append(files, []any{f.Name, f.Size, f.Mtime.Format("2006-01-02")})
			if len(files) == 200 {
				break
			}
		}
	}
	out["files"] = files
	if c := srv.Client(); c != nil {
		ctx, cancel := context.WithTimeout(r.Context(), 20*time.Second)
		defer cancel()
		res, err := c.TryCall(ctx, 1500*time.Millisecond, "ui_facts", map[string]any{"folder": d.Path})
		if err != nil {
			out["facts_error"] = err.Error()
		} else {
			out["facts"] = json.RawMessage(res)
		}
	}
	writeJSON(w, out)
}

func (app *App) models(w http.ResponseWriter, r *http.Request) {
	u := r.URL.Query().Get("url")
	app.mu.Lock()
	key := app.settings.APIKey
	if u == "" {
		u = app.settings.BaseURL
	}
	app.mu.Unlock()
	l := &LLM{BaseURL: normalizeBaseURL(u), APIKey: key}
	ms, err := l.Models(r.Context())
	if err != nil {
		httpErr(w, err)
		return
	}
	writeJSON(w, map[string]any{"models": ms})
}

func (app *App) saveSettings(w http.ResponseWriter, r *http.Request) {
	app.mu.Lock()
	s := app.settings
	app.mu.Unlock()
	if err := json.NewDecoder(r.Body).Decode(&s); err != nil {
		httpErr(w, err)
		return
	}
	s.BaseURL = normalizeBaseURL(s.BaseURL)
	if err := s.save(); err != nil {
		httpErr(w, err)
		return
	}
	app.mu.Lock()
	app.settings = s
	tree := app.tree
	app.mu.Unlock()
	// The agent and server read settings when they start; reopen to apply.
	if tree != "" {
		app.open(tree)
	}
	writeJSON(w, map[string]any{"ok": true})
}

// browse shows Windows' folder picker; a browser page can't give full paths.
func (app *App) browse(w http.ResponseWriter, r *http.Request) {
	ps := `Add-Type -AssemblyName System.Windows.Forms; ` +
		`$f = New-Object System.Windows.Forms.FolderBrowserDialog; ` +
		`$f.Description = 'Pick the folder to sort. Nothing in it will be changed.'; ` +
		`$f.ShowNewFolderButton = $false; ` +
		`$o = New-Object System.Windows.Forms.Form -Property @{TopMost=$true; ShowInTaskbar=$false}; ` +
		`if ($f.ShowDialog($o) -eq 'OK') { [Console]::OutputEncoding = [Text.Encoding]::UTF8; $f.SelectedPath }`
	cmd := exec.CommandContext(r.Context(), "powershell", "-NoProfile", "-STA", "-Command", ps)
	hideWindow(cmd)
	out, err := cmd.Output()
	if err != nil {
		httpErr(w, err)
		return
	}
	writeJSON(w, map[string]any{"path": strings.TrimSpace(string(out))})
}

func (app *App) reveal(w http.ResponseWriter, r *http.Request) {
	p := r.URL.Query().Get("path")
	if st, err := os.Stat(p); err == nil && st.IsDir() {
		exec.Command("explorer.exe", filepath.Clean(p)).Start()
	}
	writeJSON(w, map[string]any{"ok": true})
}

func (app *App) mirror(w http.ResponseWriter, r *http.Request) {
	var in struct {
		Dest   string `json:"dest"`
		Apply  bool   `json:"apply"`
		Verify bool   `json:"verify"`
	}
	json.NewDecoder(r.Body).Decode(&in)
	_, srv, _ := app.cur()
	if srv == nil {
		httpErr(w, fmt.Errorf("no folder is open"))
		return
	}
	if !app.mirrorMu.TryLock() {
		httpErr(w, fmt.Errorf("a copy is already running"))
		return
	}
	if in.Dest == "" {
		app.mu.Lock()
		in.Dest = app.tree + app.settings.MirrorSuffix
		app.mu.Unlock()
	}
	go func() {
		defer app.mirrorMu.Unlock()
		say := func(t string) { app.hub.Publish("mirror", map[string]any{"text": t}) }
		say("\x00start")
		if err := srv.runMirror(app.ctx, in.Dest, in.Apply, in.Verify, say); err != nil {
			say("! " + err.Error())
		}
		say("\x00done")
	}()
	writeJSON(w, map[string]any{"ok": true, "dest": in.Dest})
}

// prompt shows exactly what the model is given before the conversation: the
// system prompt and the tool list, as sent.
func (app *App) prompt(w http.ResponseWriter, r *http.Request) {
	ag, srv, _ := app.cur()
	if ag == nil || srv.Client() == nil {
		httpErr(w, fmt.Errorf("the tool server isn't running yet"))
		return
	}
	instr, src := projectInstructions(ag.tree, srv.Dir())
	tools := append(append([]toolDef{}, builtinTools...), mcpToolDefs("file-sorter", srv.Client().Tools)...)
	writeJSON(w, map[string]any{"system": systemPrompt(ag.tree, instr), "instructions_from": src,
		"tools": tools, "first_message": ag.settings.FirstMessage})
}
