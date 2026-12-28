package main

import (
	"crypto/sha1"
	"encoding/hex"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
)

// Where things live. Nothing is ever written into the tree being sorted.
//
//	%APPDATA%\Slopticopter       config.json, optional AGENTS.md
//	%LOCALAPPDATA%\Slopticopter  bin\ (tools), server\ (the MCP server), trees\<name>-<hash>\
//
// SLOPTICOPTER_HOME puts both under one folder, for testing.

func configDir() string {
	if h := os.Getenv("SLOPTICOPTER_HOME"); h != "" {
		return filepath.Join(h, "config")
	}
	base := os.Getenv("APPDATA")
	if base == "" {
		base, _ = os.UserConfigDir()
	}
	return filepath.Join(base, "Slopticopter")
}

func dataDir() string {
	if h := os.Getenv("SLOPTICOPTER_HOME"); h != "" {
		return filepath.Join(h, "data")
	}
	base := os.Getenv("LOCALAPPDATA")
	if base == "" {
		base, _ = os.UserCacheDir()
	}
	return filepath.Join(base, "Slopticopter")
}

func binDir() string { return filepath.Join(dataDir(), "bin") }

// treeDir is the state folder for one source tree: the index, the
// conversation, the transcript.
func treeDir(root string) string {
	clean := strings.ToLower(filepath.Clean(root))
	sum := sha1.Sum([]byte(clean))
	name := filepath.Base(filepath.Clean(root))
	name = strings.Map(func(r rune) rune {
		if strings.ContainsRune(`<>:"/\|?* `, r) || r < 32 {
			return '_'
		}
		return r
	}, name)
	if name == "" || name == "." || name == "_" {
		name = "root"
	}
	dir := filepath.Join(dataDir(), "trees", name+"-"+hex.EncodeToString(sum[:])[:10])
	os.MkdirAll(dir, 0o755)
	os.WriteFile(filepath.Join(dir, "root.txt"), []byte(filepath.Clean(root)), 0o644)
	return dir
}

type Settings struct {
	BaseURL        string  `json:"base_url"`
	Model          string  `json:"model"`
	APIKey         string  `json:"api_key"`
	Temperature    float64 `json:"temperature"`
	MaxTokens      int     `json:"max_tokens"`      // 0: not sent, as in pshagent
	RequestTimeout int     `json:"request_timeout"` // seconds of silence before a request counts as dead
	ContextWindow  int     `json:"context_window"`  // 0: ask the server
	ContextResetAt float64 `json:"context_reset_at"`
	FirstMessage   string  `json:"first_message"`
	MirrorSuffix   string  `json:"mirror_suffix"`
	LastTree       string  `json:"last_tree"`
	Splash         bool    `json:"splash"`
	// Developer overrides: use this MCP server checkout instead of the bundled
	// copy, and these tool paths instead of the downloaded ones.
	ServerProject string `json:"server_project,omitempty"`
	Xberg         string `json:"xberg,omitempty"`
	Exiftool      string `json:"exiftool,omitempty"`
	UV            string `json:"uv,omitempty"`
}

func defaultSettings() Settings {
	return Settings{
		BaseURL:        "http://127.0.0.1:5001/v1",
		APIKey:         "local",
		Temperature:    0.4,
		RequestTimeout: 600,
		ContextResetAt: 0.85,
		FirstMessage:   "Index this folder",
		MirrorSuffix:   ".Organized",
		Splash:         true,
	}
}

func settingsPath() string { return filepath.Join(configDir(), "config.json") }

func loadSettings() Settings {
	s := defaultSettings()
	if b, err := os.ReadFile(settingsPath()); err == nil {
		json.Unmarshal(b, &s)
	}
	if s.FirstMessage == "" {
		s.FirstMessage = "Index this folder"
	}
	if s.ContextResetAt <= 0 || s.ContextResetAt > 1 {
		s.ContextResetAt = 0.85
	}
	if s.RequestTimeout <= 0 {
		s.RequestTimeout = 600
	}
	return s
}

func (s Settings) save() error {
	b, err := json.MarshalIndent(s, "", "  ")
	if err != nil {
		return err
	}
	return writeAtomic(settingsPath(), b)
}

func writeAtomic(path string, data []byte) error {
	os.MkdirAll(filepath.Dir(path), 0o755)
	tmp := path + ".tmp"
	if err := os.WriteFile(tmp, data, 0o644); err != nil {
		return err
	}
	return os.Rename(tmp, path)
}
