package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path"
	"path/filepath"
	"strings"
	"sync"
	"time"
)

// The agent loop: pshagent's, minus the terminal. Each step sends the whole
// conversation with the context note on the newest message, appends the
// reply, runs its tool calls in order, and appends their results. Unlike
// pshagent it can be paused, takes messages mid-run, waits out a dead model
// server, and starts a clean conversation when the context fills.

type Agent struct {
	tree     string // OS form
	dir      string // state folder
	settings Settings
	hub      *Hub
	inv      *Inventory
	server   *ServerProc
	llm      *LLM
	model    string
	window   int

	mu          sync.Mutex
	msgs        []Msg
	tools       []toolDef
	counted     int // tokens the server counted, for msgs[:countedN]
	countedN    int
	state       string
	detail      string
	paused      bool
	started     bool
	stopping    bool
	inbox       []string
	asking      string
	answer      chan string
	wake        chan struct{}
	cancelReq   context.CancelFunc
	cwd         string // the server's "you_are_at"
	plan        *Plan
	lastEst     json.RawMessage
	stats       Stats
	notes       string
	loops       int             // repetition loops in a row
	findability json.RawMessage // ui_estimate: both scores, where the cost is
}

type Stats struct {
	Calls        map[string]int `json:"calls"`
	ToolSecs     float64        `json:"tool_secs"`
	ModelSecs    float64        `json:"model_secs"`
	Turns        int            `json:"turns"`
	Resets       int            `json:"resets"`
	Loops        int            `json:"loops"`
	ServerWaits  int            `json:"server_waits"`
	TokensPerSec float64        `json:"tps"`
	PromptPerSec float64        `json:"pps"`
	Used         int            `json:"used"`
	Generated    int            `json:"generated"`
	Started      time.Time      `json:"started"`
	Active       float64        `json:"active_secs"`
}

type session struct {
	Format   string `json:"format"`
	Messages []Msg  `json:"messages"`
	Counted  int    `json:"counted"`
	CountedN int    `json:"counted_n"`
	Cwd      string `json:"cwd"`
	Stats    Stats  `json:"stats"`
	Notes    string `json:"notes"`
	Started  bool   `json:"started"`
}

func newAgent(tree string, s Settings, hub *Hub, inv *Inventory, srv *ServerProc) *Agent {
	a := &Agent{tree: filepath.Clean(tree), dir: treeDir(tree), settings: s, hub: hub, inv: inv,
		server: srv, wake: make(chan struct{}, 1), answer: make(chan string, 1), state: "ready",
		cwd: normPath(filepath.Clean(tree))}
	a.llm = &LLM{BaseURL: normalizeBaseURL(s.BaseURL), APIKey: s.APIKey,
		Idle: time.Duration(s.RequestTimeout) * time.Second}
	a.stats.Calls = map[string]int{}
	a.load()
	return a
}

const sessionFormat = "slopticopter/1"

func (a *Agent) sessionPath() string { return filepath.Join(a.dir, "conversation.json") }

func (a *Agent) load() {
	b, err := os.ReadFile(a.sessionPath())
	if err != nil {
		return
	}
	var s session
	if json.Unmarshal(b, &s) != nil || s.Format != sessionFormat {
		return
	}
	// Quitting between a reply and its last tool result leaves calls with no
	// answers; drop that reply and its partial results, and let the model
	// make it again.
	for i := len(s.Messages) - 1; i >= 0; i-- {
		m := s.Messages[i]
		if m.Role == "tool" {
			continue
		}
		if m.Role == "assistant" && len(m.ToolCalls) > len(s.Messages)-1-i {
			s.Messages = s.Messages[:i]
		}
		break
	}
	a.msgs, a.counted, a.countedN = s.Messages, s.Counted, s.CountedN
	if a.countedN > len(a.msgs) {
		a.counted, a.countedN = 0, 0
	}
	if s.Cwd != "" {
		a.cwd = s.Cwd
	}
	a.stats = s.Stats
	if a.stats.Calls == nil {
		a.stats.Calls = map[string]int{}
	}
	a.notes = s.Notes
	a.started = s.Started
	if a.started {
		a.paused = true
		a.state = "paused"
		a.detail = "Press Resume to carry on where it stopped."
	}
}

func (a *Agent) save() {
	a.mu.Lock()
	s := session{Format: sessionFormat, Messages: a.msgs, Counted: a.counted, CountedN: a.countedN, Cwd: a.cwd,
		Stats: a.stats, Notes: a.notes, Started: a.started}
	b, err := json.Marshal(s)
	a.mu.Unlock()
	if err == nil {
		writeAtomic(a.sessionPath(), b)
	}
}

// ------------------------------------------------------------- controls

func (a *Agent) poke() {
	select {
	case a.wake <- struct{}{}:
	default:
	}
}

func (a *Agent) Start(notes string) {
	a.mu.Lock()
	if !a.started {
		a.started = true
		a.notes = strings.TrimSpace(notes)
		a.stats.Started = time.Now()
	}
	a.paused = false
	a.mu.Unlock()
	a.poke()
}

func (a *Agent) Pause() {
	a.mu.Lock()
	a.paused = true
	cancel := a.cancelReq
	a.mu.Unlock()
	if cancel != nil {
		cancel() // mid-thought: drop the partial reply; Resume asks again
	}
	a.poke()
}

func (a *Agent) Resume() {
	a.mu.Lock()
	if !a.started {
		a.started = true
		a.stats.Started = time.Now()
	}
	a.paused = false
	a.mu.Unlock()
	a.poke()
}

func (a *Agent) Stop() {
	a.mu.Lock()
	a.stopping = true
	cancel := a.cancelReq
	a.mu.Unlock()
	if cancel != nil {
		cancel()
	}
	a.poke()
}

// Send queues a message for the model, delivered before its next request;
// while it is asking a question, the message is the answer.
func (a *Agent) Send(text string) {
	text = strings.TrimSpace(text)
	if text == "" {
		return
	}
	a.mu.Lock()
	if a.asking != "" {
		a.asking = ""
		a.mu.Unlock()
		a.answer <- text
		return
	}
	if !a.started {
		if a.notes != "" {
			a.notes += "\n"
		}
		a.notes += text
		a.mu.Unlock()
		a.event("notes", map[string]any{"notes": a.notes, "text": text})
		return
	}
	a.inbox = append(a.inbox, text)
	a.mu.Unlock()
	a.event("queued", map[string]any{"text": text})
	a.poke()
}

func (a *Agent) setState(state, detail string) {
	a.mu.Lock()
	a.state, a.detail = state, detail
	a.mu.Unlock()
	a.hub.Publish("state", map[string]any{"state": state, "detail": detail})
}

// event publishes to the GUI and appends to the transcript.
func (a *Agent) event(kind string, data map[string]any) {
	data["t"] = time.Now().Format(time.RFC3339)
	a.hub.Publish(kind, data)
	rec := map[string]any{"kind": kind, "data": data}
	if b, err := json.Marshal(rec); err == nil {
		if f, err := os.OpenFile(filepath.Join(a.dir, "events.jsonl"),
			os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o644); err == nil {
			f.Write(append(b, '\n'))
			f.Close()
		}
	}
}

// ---------------------------------------------------------------- loop

func (a *Agent) Run(ctx context.Context) {
	a.refreshPlan(ctx)
	for {
		if ctx.Err() != nil {
			return
		}
		a.mu.Lock()
		stopping, paused, started := a.stopping, a.paused, a.started
		a.mu.Unlock()
		if stopping {
			a.save()
			return
		}
		if !started || paused {
			if !started {
				a.setState("ready", "Pick a folder and press Start.")
			} else {
				a.setState("paused", "Paused. Messages you send now are delivered when it resumes.")
			}
			a.waitWake(ctx)
			continue
		}
		if err := a.ensureReady(ctx); err != nil {
			a.waitServer(ctx, err)
			continue
		}
		if len(a.msgs) == 0 {
			a.freshStart("")
		}
		a.deliverInbox()
		if last := a.msgs[len(a.msgs)-1]; last.Role == "assistant" && len(last.ToolCalls) == 0 {
			a.setState("your_turn", "The agent finished its turn. Reply to it, or press Continue.")
			a.waitWake(ctx)
			continue
		}
		a.step(ctx)
	}
}

func (a *Agent) waitWake(ctx context.Context) {
	select {
	case <-a.wake:
	case <-ctx.Done():
	}
}

func (a *Agent) sleep(ctx context.Context, d time.Duration) {
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-t.C:
	case <-a.wake:
	case <-ctx.Done():
	}
}

// ensureReady makes sure there is a model and a running tool server.
func (a *Agent) ensureReady(ctx context.Context) error {
	if a.model == "" {
		a.setState("connecting", "Asking "+a.llm.BaseURL+" which models it has.")
		ms, err := a.llm.Models(ctx)
		if err != nil {
			return err
		}
		if len(ms) == 0 {
			return fmt.Errorf("%w: the server lists no models", errServerDown)
		}
		pick := ""
		for _, m := range ms {
			if m.ID == a.settings.Model {
				pick = m.ID
			}
		}
		if pick == "" {
			for _, m := range ms {
				if m.Loaded {
					pick = m.ID
					break
				}
			}
		}
		if pick == "" {
			pick = ms[0].ID
		}
		a.model = pick
		a.window = a.settings.ContextWindow
		if a.window <= 0 {
			a.window = a.llm.ContextWindow(ctx, pick)
		}
		a.event("model", map[string]any{"model": pick, "window": a.window, "url": a.llm.BaseURL})
	}
	if a.server.Client() == nil {
		a.setState("starting", "Starting the tool server.")
		if err := a.server.Start(ctx); err != nil {
			return err
		}
	}
	if a.tools == nil {
		a.tools = append(append([]toolDef{}, builtinTools...), mcpToolDefs("file-sorter", a.server.Client().Tools)...)
	}
	return nil
}

func (a *Agent) waitServer(ctx context.Context, err error) {
	a.mu.Lock()
	a.stats.ServerWaits++
	a.mu.Unlock()
	wait := 5 * time.Second
	for {
		a.setState("waiting", fmt.Sprintf("%s Trying again in %s.", friendly(err, a.llm.BaseURL), wait))
		a.sleep(ctx, wait)
		a.mu.Lock()
		stop := a.stopping || a.paused
		a.mu.Unlock()
		if stop || ctx.Err() != nil {
			return
		}
		if err = a.ensureReady(ctx); err == nil {
			return
		}
		wait = min(wait*2, 120*time.Second)
	}
}

func (a *Agent) systemMessage() Msg {
	instr, src := projectInstructions(a.tree, a.server.Dir())
	a.event("prompt", map[string]any{"source": src})
	return Msg{Role: "system", Content: text(systemPrompt(a.tree, instr))}
}

// freshStart begins a clean conversation, as a person running pshagent would
// after a full context: the same prompt and the same first message. The
// index holds everything decided so far.
func (a *Agent) freshStart(why string) {
	first := a.settings.FirstMessage
	if a.notes != "" {
		first += "\n\n" + a.notes
	}
	sys := a.systemMessage()
	a.mu.Lock()
	a.msgs = []Msg{sys, {Role: "user", Content: text(first)}}
	a.counted, a.countedN = 0, 0
	if why != "" {
		a.stats.Resets++
	}
	a.mu.Unlock()
	a.event("user", map[string]any{"text": first, "fresh": true, "why": why})
	a.save()
}

func (a *Agent) deliverInbox() {
	a.mu.Lock()
	in := a.inbox
	a.inbox = nil
	a.mu.Unlock()
	if len(in) == 0 {
		return
	}
	t := strings.Join(in, "\n\n")
	a.mu.Lock()
	a.msgs = append(a.msgs, Msg{Role: "user", Content: text(t)})
	a.mu.Unlock()
	a.event("user", map[string]any{"text": t})
	a.save()
}

func (a *Agent) used() (int, bool) {
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.countedN > 0 && a.countedN <= len(a.msgs) {
		rest := a.msgs[a.countedN:]
		if len(rest) == 0 {
			return a.counted, true
		}
		b, _ := json.Marshal(rest)
		return a.counted + len([]rune(string(b)))/4 + 1, false
	}
	b1, _ := json.Marshal(a.msgs)
	b2, _ := json.Marshal(a.tools)
	return len([]rune(string(b1)))/4 + 1 + len([]rune(string(b2)))/4 + 1, false
}

func (a *Agent) step(ctx context.Context) {
	used, exact := a.used()
	a.mu.Lock()
	msgs := append([]Msg{}, a.msgs...)
	a.mu.Unlock()
	last := msgs[len(msgs)-1]
	note := contextNote(used, exact, a.window)
	if last.Content != nil {
		last.Content = text(*last.Content + "\n\n" + note)
		msgs[len(msgs)-1] = last
	} else {
		msgs = append(msgs, Msg{Role: "user", Content: text(note)})
	}
	payload := map[string]any{
		"model":       a.model,
		"messages":    msgs,
		"temperature": a.settings.Temperature,
		"tools":       a.tools,
		"tool_choice": "auto",
	}
	if a.settings.MaxTokens > 0 {
		payload["max_tokens"] = a.settings.MaxTokens
	}

	rctx, cancel := context.WithCancel(ctx)
	a.mu.Lock()
	a.cancelReq = cancel
	a.mu.Unlock()
	a.setState("thinking", fmt.Sprintf("Waiting for %s (%s of context in use).", a.model, commas(used)))
	a.hub.Publish("turn_start", map[string]any{"used": used, "window": a.window})
	t0 := time.Now()
	var text strings.Builder
	looped := false
	lastCheck := 0
	turn, err := a.llm.Stream(rctx, payload, func(kind, s string) {
		a.hub.Publish("delta", map[string]any{"k": kind, "s": s})
		if kind != "reasoning" && kind != "content" {
			return
		}
		text.WriteString(s)
		if text.Len()-lastCheck >= 400 {
			lastCheck = text.Len()
			if repeating(text.String()) {
				looped = true
				cancel()
			}
		}
	})
	cancel()
	a.mu.Lock()
	a.cancelReq = nil
	a.mu.Unlock()
	secs := time.Since(t0).Seconds()
	if err != nil && looped {
		// The model is saying the same few lines over and over; it doesn't
		// stop by itself. Sampling differs each time, so ask again.
		a.hub.Publish("turn_abort", map[string]any{"error": "repeating itself"})
		a.mu.Lock()
		a.loops++
		n := a.loops
		a.stats.Loops++
		a.mu.Unlock()
		if n >= 3 {
			a.event("error", map[string]any{"text": "The model got stuck repeating itself three times in a row. Paused: Resume to try again, or send it a message first."})
			a.mu.Lock()
			a.loops = 0
			a.paused = true
			a.mu.Unlock()
			return
		}
		a.event("error", map[string]any{"text": fmt.Sprintf("The model was repeating itself (after %s of output); stopped it and asked again.", commas(text.Len()))})
		return
	}
	if err != nil {
		a.hub.Publish("turn_abort", map[string]any{"error": err.Error()})
		var re *requestError
		switch {
		case errors.Is(err, context.Canceled):
			return // paused or stopped
		case errors.As(err, &re):
			a.event("error", map[string]any{"text": "The model server refused the request: " + re.msg})
			if strings.Contains(strings.ToLower(re.msg), "context") && len(a.msgs) > 2 {
				a.freshStart("the server said the conversation no longer fits")
				return
			}
			a.mu.Lock()
			a.paused = true
			a.mu.Unlock()
			return
		default:
			a.model = "" // re-check the server, and the model, when it is back
			a.waitServer(ctx, err)
			return
		}
	}

	msg := turn.Message()
	a.mu.Lock()
	a.loops = 0
	a.msgs = append(a.msgs, msg)
	if turn.Usage.PromptTokens > 0 {
		a.counted = turn.Usage.PromptTokens + turn.Usage.CompletionTokens
		a.countedN = len(a.msgs)
	}
	a.stats.Turns++
	a.stats.ModelSecs += secs
	a.stats.Active += secs
	a.stats.TokensPerSec, a.stats.PromptPerSec = turn.TokensPerSec, turn.PromptPerSec
	a.stats.Used = a.counted
	a.stats.Generated += turn.Usage.CompletionTokens
	a.mu.Unlock()
	a.save()
	calls := []map[string]any{}
	for _, tc := range turn.ToolCalls {
		calls = append(calls, map[string]any{"id": tc.ID, "name": tc.Function.Name, "args": tc.Function.Arguments})
	}
	a.event("assistant", map[string]any{"content": turn.Content, "reasoning": turn.Reasoning,
		"calls": calls, "secs": secs, "prompt_tokens": turn.Usage.PromptTokens,
		"completion_tokens": turn.Usage.CompletionTokens, "tps": turn.TokensPerSec,
		"pps": turn.PromptPerSec, "window": a.window, "finish": turn.FinishReason})

	a.runTools(ctx, turn.ToolCalls)

	if a.window > 0 && float64(turn.Usage.PromptTokens+turn.Usage.CompletionTokens) > a.settings.ContextResetAt*float64(a.window) {
		a.freshStart(fmt.Sprintf("context %d%% full", 100*(turn.Usage.PromptTokens+turn.Usage.CompletionTokens)/a.window))
	}
}

func (a *Agent) runTools(ctx context.Context, calls []ToolCall) {
	awaiting := false
	for _, c := range calls {
		if c.Function.Name == "ask_user" {
			awaiting = true
		}
	}
	changed := false
	for _, c := range calls {
		name := c.Function.Name
		var result string
		var args map[string]any
		t0 := time.Now()
		folder := ""
		if err := json.Unmarshal([]byte(c.Function.Arguments), &args); err != nil || args == nil {
			if err == nil {
				err = errors.New("tool arguments must be a JSON object")
			}
			result = "ERROR: invalid tool arguments: " + err.Error()
		} else if awaiting && name != "ask_user" {
			result = "SKIPPED: The model must read the user's answer before making another tool call."
		} else if name == "ask_user" {
			result = a.ask(ctx, args)
		} else if !a.isMCPTool(name) {
			result = "ERROR: unknown tool: " + name
		} else {
			folder = a.folderOf(name, args)
			a.setState("tool", fmt.Sprintf("Running %s%s.", name, describeArgs(args)))
			a.hub.Publish("tool_start", map[string]any{"id": c.ID, "name": name, "args": args, "folder": folder})
			result = a.callMCP(ctx, name, args)
			if name == "assign" || name == "inspect" {
				changed = true
			}
		}
		if ctx.Err() != nil {
			return // shutting down: no result is recorded, and the call is made again next time
		}
		result = limitText(result, "tool result")
		secs := time.Since(t0).Seconds()
		a.mu.Lock()
		a.msgs = append(a.msgs, Msg{Role: "tool", ToolCallID: c.ID, Content: text(result)})
		a.stats.Calls[name]++
		a.stats.ToolSecs += secs
		a.stats.Active += secs
		a.mu.Unlock()
		a.save()
		if name == "survey" {
			folder = a.cwdFrom(result, folder)
		} else {
			a.cwdFrom(result, "")
		}
		a.event("tool", map[string]any{"id": c.ID, "name": name, "args": args, "result": result,
			"secs": secs, "folder": folder})
		if est := estimateOf(result); est != nil {
			a.mu.Lock()
			a.lastEst = est
			a.mu.Unlock()
			a.hub.Publish("estimate", map[string]any{"estimate": est})
		}
	}
	if changed {
		a.refreshPlan(ctx)
	}
}

func (a *Agent) isMCPTool(name string) bool {
	for _, t := range a.tools {
		if t.Function.Name == name && name != "ask_user" {
			return true
		}
	}
	return false
}

func (a *Agent) callMCP(ctx context.Context, name string, args map[string]any) string {
	if ctx.Err() != nil {
		return ""
	}
	c := a.server.Client()
	if c == nil || isClosed(c.Dead()) {
		// One automatic restart, as pshagent does.
		a.event("error", map[string]any{"text": "The tool server had stopped; restarting it."})
		if err := a.server.Start(ctx); err != nil {
			return "ERROR: " + err.Error()
		}
		c = a.server.Client()
	}
	res, err := c.Call(ctx, name, args)
	if err != nil {
		return "ERROR: " + err.Error()
	}
	return res
}

func (a *Agent) ask(ctx context.Context, args map[string]any) string {
	q, _ := args["question"].(string)
	if strings.TrimSpace(q) == "" {
		return "ERROR: ValueError: question must be a non-empty string"
	}
	a.mu.Lock()
	a.asking = q
	a.mu.Unlock()
	a.event("ask", map[string]any{"question": q})
	a.setState("asking", "The agent is asking you something.")
	select {
	case ans := <-a.answer:
		a.event("answer", map[string]any{"text": ans})
		return "The user answered:\n" + ans
	case <-ctx.Done():
		return "The user declined to answer."
	}
}

// ------------------------------------------------------------ the GUI's view

func (a *Agent) refreshPlan(ctx context.Context) {
	c := a.server.Client()
	if c == nil {
		return
	}
	raw, err := c.Call(ctx, "ui_plan", nil)
	if err != nil {
		return
	}
	p, err := buildPlan(a.inv, raw)
	if err != nil {
		return
	}
	a.mu.Lock()
	a.plan = p
	a.mu.Unlock()
	a.hub.Publish("plan", map[string]any{"placed": p.Placed, "rules": len(p.Rules)})
	if est, err := c.Call(ctx, "ui_estimate", nil); err == nil && json.Valid([]byte(est)) {
		a.mu.Lock()
		a.findability = json.RawMessage(est)
		a.mu.Unlock()
		a.hub.Publish("findability", map[string]any{})
	}
}

// folderOf is the source folder a call is about, for the GUI: the literal
// part of the pattern, resolved against where the agent is.
func (a *Agent) folderOf(name string, args map[string]any) string {
	var pat string
	switch name {
	case "survey":
		pat, _ = args["path"].(string)
	case "inspect":
		pat, _ = args["target"].(string)
	case "assign":
		pat, _ = args["match"].(string)
	}
	a.mu.Lock()
	cwd := a.cwd
	a.mu.Unlock()
	if pat == "" || strings.HasPrefix(pat, "re:") || strings.HasPrefix(pat, "cluster:") {
		return cwd
	}
	pat = strings.ReplaceAll(strings.TrimSpace(pat), `\`, "/")
	if i := strings.IndexAny(pat, "*?[{"); i >= 0 {
		pat = pat[:i]
		if j := strings.LastIndex(pat, "/"); j >= 0 {
			pat = pat[:j]
		} else {
			pat = ""
		}
	}
	if !(strings.HasPrefix(pat, "/") || (len(pat) > 1 && pat[1] == ':')) {
		pat = strings.TrimRight(cwd, "/") + "/" + pat
	}
	return a.inv.Dirs[a.inv.DirFor(path.Clean(pat))].Path
}

// cwdFrom reads "you_are_at" from a result's job block.
func (a *Agent) cwdFrom(result, fallback string) string {
	var r struct {
		Job struct {
			At string `json:"you_are_at"`
		} `json:"job"`
	}
	if json.Unmarshal([]byte(result), &r) == nil && r.Job.At != "" {
		a.mu.Lock()
		a.cwd = r.Job.At
		a.mu.Unlock()
		return r.Job.At
	}
	return fallback
}

func estimateOf(result string) json.RawMessage {
	var r struct {
		Estimate json.RawMessage `json:"estimate"`
	}
	if json.Unmarshal([]byte(result), &r) == nil && len(r.Estimate) > 0 {
		return r.Estimate
	}
	return nil
}

func describeArgs(args map[string]any) string {
	for _, k := range []string{"target", "match", "path", "view"} {
		if v, ok := args[k].(string); ok && v != "" {
			return " " + short(v, 80)
		}
	}
	return ""
}

func short(s string, n int) string {
	r := []rune(s)
	if len(r) <= n {
		return s
	}
	return string(r[:n-1]) + "…"
}

func isClosed(ch <-chan struct{}) bool {
	select {
	case <-ch:
		return true
	default:
		return false
	}
}

// friendly says what went wrong without the Go plumbing.
func friendly(err error, url string) string {
	e := err.Error()
	l := strings.ToLower(e)
	switch {
	case strings.Contains(l, "actively refused") || strings.Contains(l, "connection refused"):
		return "The model server at " + url + " isn't answering (connection refused)."
	case strings.Contains(l, "no such host"):
		return "Can't find the model server's host (" + url + ")."
	case strings.Contains(l, "timeout") || strings.Contains(l, "no data for"):
		return "The model server stopped responding."
	case strings.Contains(l, "http 5"):
		return "The model server had an error: " + short(strings.TrimPrefix(e, "server down: "), 160)
	case strings.Contains(l, "mcp server") || strings.Contains(l, "indexing") || strings.Contains(l, "uv"):
		return "The tool server didn't start: " + short(e, 200)
	}
	return short(strings.TrimPrefix(e, "server down: "), 200)
}

// repeating reports a generation stuck in a loop: the last 200 characters
// occur at least four times in the last 3,000. Ordinary reasoning doesn't
// repeat a passage that long, that often, that close together.
func repeating(s string) bool {
	const window, key, times = 3000, 200, 4
	if len(s) < window {
		return false
	}
	tail := s[len(s)-window:]
	return strings.Count(tail, tail[len(tail)-key:]) >= times
}
