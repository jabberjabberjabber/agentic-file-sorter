// Slopticopter: a local LLM agent that organizes a folder tree far larger
// than its context, then copies it into the layout it decided on. The source
// is never modified.
//
// This program is the harness and the window: it runs the agent loop, talks
// to the model server, and runs the file-sorter MCP server (Python, under uv)
// as the agent's tools. The window is a page served on 127.0.0.1, shown in an
// app-mode browser window.
package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"log"
	"net"
	"net/http"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"strings"
	"time"
)

const version = "0.3.0"

func main() {
	noWindow := flag.Bool("no-window", false, "serve the page but don't open a window (prints the URL)")
	port := flag.Int("port", 0, "port for the page (default: any free one)")
	flag.Parse()

	os.MkdirAll(dataDir(), 0o755)
	logf, _ := os.OpenFile(filepath.Join(dataDir(), "slopticopter.log"), os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o644)
	if logf != nil {
		log.SetOutput(logf)
	}

	// One instance: a second launch just opens another window on the first.
	if url := runningInstance(); url != "" {
		if !*noWindow {
			openWindow(url)
		}
		return
	}

	ln, err := net.Listen("tcp", fmt.Sprintf("127.0.0.1:%d", *port))
	if err != nil {
		log.Fatal(err)
	}
	url := fmt.Sprintf("http://%s/", ln.Addr())
	writeAtomic(filepath.Join(dataDir(), "instance.json"), []byte(fmt.Sprintf(`{"url":%q,"pid":%d}`, url, os.Getpid())))

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt)
	defer stop()
	app := &App{hub: newHub(), ctx: ctx, settings: loadSettings(), quit: make(chan struct{})}
	go http.Serve(ln, app.routes())
	log.Printf("Slopticopter %s at %s", version, url)

	if app.settings.LastTree != "" {
		if err := app.open(app.settings.LastTree); err != nil {
			log.Print(err)
		}
	}
	if _, err := os.Stat(shortcutPath()); err != nil {
		if _, err := makeShortcut(); err != nil {
			log.Print("Start menu: ", err)
		}
	}
	if *noWindow {
		fmt.Println(url)
	} else {
		openWindow(url)
	}

	// Closing the last window ends the program; everything is saved and
	// opening it again picks up where it was.
	tick := time.NewTicker(2 * time.Second)
	defer tick.Stop()
	for {
		select {
		case <-ctx.Done():
			app.close()
			return
		case <-app.quit:
			app.close()
			return
		case <-tick.C:
			if !*noWindow && app.hub.idle() > 20*time.Second {
				app.close()
				return
			}
		}
	}
}

func runningInstance() string {
	b, err := os.ReadFile(filepath.Join(dataDir(), "instance.json"))
	if err != nil {
		return ""
	}
	var in struct{ URL string }
	if json.Unmarshal(b, &in) != nil || in.URL == "" {
		return ""
	}
	c := http.Client{Timeout: time.Second}
	resp, err := c.Get(in.URL + "api/ping")
	if err != nil {
		return ""
	}
	resp.Body.Close()
	return in.URL
}

// openWindow shows the page in an app-mode window (no tabs, no address bar)
// with its own profile, so it is its own window and closes with the program.
func openWindow(url string) {
	for _, exe := range browserCandidates() {
		if _, err := os.Stat(exe); err != nil {
			continue
		}
		cmd := exec.Command(exe, "--app="+url,
			"--user-data-dir="+filepath.Join(dataDir(), "window"),
			"--window-size=1600,1000", "--no-first-run", "--no-default-browser-check",
			"--disable-features=Translate")
		if cmd.Start() == nil {
			return
		}
	}
	exec.Command("rundll32", "url.dll,FileProtocolHandler", url).Start()
}

func browserCandidates() []string {
	var out []string
	for _, base := range []string{os.Getenv("ProgramFiles(x86)"), os.Getenv("ProgramFiles"), os.Getenv("LOCALAPPDATA")} {
		if base == "" {
			continue
		}
		out = append(out,
			filepath.Join(base, `Microsoft\Edge\Application\msedge.exe`),
			filepath.Join(base, `Google\Chrome\Application\chrome.exe`),
			filepath.Join(base, `BraveSoftware\Brave-Browser\Application\brave.exe`),
			filepath.Join(base, `Chromium\Application\chrome.exe`))
	}
	return out
}

func shortcutPath() string {
	return filepath.Join(os.Getenv("APPDATA"), `Microsoft\Windows\Start Menu\Programs\Slopticopter.lnk`)
}

func makeShortcut() (string, error) {
	exe, err := os.Executable()
	if err != nil {
		return "", err
	}
	if strings.Contains(strings.ToLower(exe), `\go-build`) {
		return "", fmt.Errorf("not from a temporary build")
	}
	lnk := shortcutPath()
	ps := `$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:LNK); ` +
		`$s.TargetPath = $env:TARGET; $s.WorkingDirectory = $env:WD; ` +
		`$s.Description = 'Slopticopter: agentic file sorting'; $s.Save()`
	cmd := exec.Command("powershell", "-NoProfile", "-Command", ps)
	cmd.Env = append(os.Environ(), "LNK="+lnk, "TARGET="+exe, "WD="+filepath.Dir(exe))
	hideWindow(cmd)
	if out, err := cmd.CombinedOutput(); err != nil {
		return "", fmt.Errorf("%v: %s", err, out)
	}
	return lnk, nil
}
