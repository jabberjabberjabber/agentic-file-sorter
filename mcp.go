package main

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

// An MCP client for one local server over stdio: newline-delimited JSON-RPC,
// the same handshake pshagent does. Calls are serialized: the server keeps
// one DuckDB connection, and the GUI's own queries must not interleave with
// the agent's.

const mcpProtocolVersion = "2025-06-18"

type MCPClient struct {
	Name  string
	cmd   *exec.Cmd
	stdin io.WriteCloser
	seq   atomic.Int64

	mu      sync.Mutex // guards pending
	pending map[int64]chan rpcReply
	dead    chan struct{}
	deadErr error

	callMu sync.Mutex // one tools/call at a time
	sendMu sync.Mutex
	Tools  []MCPTool
	stderr *tailBuffer
}

type rpcReply struct {
	Result json.RawMessage
	Err    *rpcError
}

type rpcError struct {
	Code    int    `json:"code"`
	Message string `json:"message"`
}

func startMCP(ctx context.Context, name string, argv []string, dir string, env []string, logw io.Writer) (*MCPClient, error) {
	cmd := exec.Command(argv[0], argv[1:]...)
	cmd.Dir = dir
	cmd.Env = append(os.Environ(), env...)
	hideWindow(cmd)
	stdin, err := cmd.StdinPipe()
	if err != nil {
		return nil, err
	}
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		return nil, err
	}
	c := &MCPClient{Name: name, cmd: cmd, stdin: stdin, pending: map[int64]chan rpcReply{},
		dead: make(chan struct{}), stderr: &tailBuffer{max: 40, w: logw}}
	cmd.Stderr = c.stderr
	if err := cmd.Start(); err != nil {
		return nil, fmt.Errorf("cannot start %s: %w", argv[0], err)
	}
	go c.read(stdout)
	go func() {
		err := cmd.Wait()
		c.mu.Lock()
		if err == nil {
			err = errors.New("exited")
		}
		c.deadErr = fmt.Errorf("MCP server %s stopped (%v). %s", name, err, c.stderr.String())
		for id, ch := range c.pending {
			close(ch)
			delete(c.pending, id)
		}
		c.mu.Unlock()
		close(c.dead)
	}()

	ictx, cancel := context.WithTimeout(ctx, 180*time.Second) // first start may install packages
	defer cancel()
	if _, err := c.request(ictx, "initialize", map[string]any{
		"protocolVersion": mcpProtocolVersion,
		"capabilities":    map[string]any{},
		"clientInfo":      map[string]any{"name": "slopticopter", "version": version},
	}); err != nil {
		c.Close()
		return nil, err
	}
	c.notify("notifications/initialized")
	var cursor string
	for range 100 {
		params := map[string]any{}
		if cursor != "" {
			params["cursor"] = cursor
		}
		raw, err := c.request(ictx, "tools/list", params)
		if err != nil {
			c.Close()
			return nil, err
		}
		var page struct {
			Tools      []MCPTool `json:"tools"`
			NextCursor string    `json:"nextCursor"`
		}
		if err := json.Unmarshal(raw, &page); err != nil {
			c.Close()
			return nil, fmt.Errorf("%s: tools/list: %w", name, err)
		}
		c.Tools = append(c.Tools, page.Tools...)
		if page.NextCursor == "" {
			break
		}
		cursor = page.NextCursor
	}
	return c, nil
}

func (c *MCPClient) read(r io.Reader) {
	br := bufio.NewReaderSize(r, 1<<20)
	for {
		line, err := br.ReadBytes('\n')
		if len(strings.TrimSpace(string(line))) > 0 {
			var msg struct {
				ID     *int64          `json:"id"`
				Method string          `json:"method"`
				Result json.RawMessage `json:"result"`
				Error  *rpcError       `json:"error"`
			}
			if json.Unmarshal(line, &msg) == nil && msg.ID != nil && msg.Method == "" {
				c.mu.Lock()
				ch := c.pending[*msg.ID]
				delete(c.pending, *msg.ID)
				c.mu.Unlock()
				if ch != nil {
					ch <- rpcReply{msg.Result, msg.Error}
				}
			} else if msg.ID != nil && msg.Method != "" {
				// A request from the server (ping, sampling...): answer ping, refuse the rest.
				if msg.Method == "ping" {
					c.send(map[string]any{"jsonrpc": "2.0", "id": *msg.ID, "result": map[string]any{}})
				} else {
					c.send(map[string]any{"jsonrpc": "2.0", "id": *msg.ID,
						"error": map[string]any{"code": -32601, "message": "not supported"}})
				}
			}
		}
		if err != nil {
			return
		}
	}
}

func (c *MCPClient) send(msg any) error {
	b, err := json.Marshal(msg)
	if err != nil {
		return err
	}
	c.sendMu.Lock()
	defer c.sendMu.Unlock()
	_, err = c.stdin.Write(append(b, '\n'))
	return err
}

func (c *MCPClient) notify(method string) {
	c.send(map[string]any{"jsonrpc": "2.0", "method": method})
}

func (c *MCPClient) request(ctx context.Context, method string, params any) (json.RawMessage, error) {
	id := c.seq.Add(1)
	ch := make(chan rpcReply, 1)
	c.mu.Lock()
	if c.deadErr != nil {
		c.mu.Unlock()
		return nil, c.deadErr
	}
	c.pending[id] = ch
	c.mu.Unlock()
	if err := c.send(map[string]any{"jsonrpc": "2.0", "id": id, "method": method, "params": params}); err != nil {
		return nil, fmt.Errorf("MCP server %s: %w", c.Name, err)
	}
	select {
	case r, ok := <-ch:
		if !ok {
			return nil, c.deadErr
		}
		if r.Err != nil {
			return nil, fmt.Errorf("MCP server %s: %s", c.Name, r.Err.Message)
		}
		return r.Result, nil
	case <-ctx.Done():
		c.mu.Lock()
		delete(c.pending, id)
		c.mu.Unlock()
		c.send(map[string]any{"jsonrpc": "2.0", "method": "notifications/cancelled",
			"params": map[string]any{"requestId": id, "reason": "cancelled"}})
		return nil, ctx.Err()
	}
}

// Call runs a tool and returns its result flattened to text, exactly as
// pshagent's format_mcp_result does.
func (c *MCPClient) Call(ctx context.Context, tool string, args map[string]any) (string, error) {
	c.callMu.Lock()
	defer c.callMu.Unlock()
	return c.call(ctx, tool, args)
}

// TryCall is for the GUI: it gives up rather than queue behind a long
// agent call.
func (c *MCPClient) TryCall(ctx context.Context, wait time.Duration, tool string, args map[string]any) (string, error) {
	deadline := time.Now().Add(wait)
	for !c.callMu.TryLock() {
		if time.Now().After(deadline) {
			return "", errBusy
		}
		time.Sleep(50 * time.Millisecond)
	}
	defer c.callMu.Unlock()
	return c.call(ctx, tool, args)
}

var errBusy = errors.New("the server is busy with the agent's call")

func (c *MCPClient) call(ctx context.Context, tool string, args map[string]any) (string, error) {
	if args == nil {
		args = map[string]any{}
	}
	raw, err := c.request(ctx, "tools/call", map[string]any{"name": tool, "arguments": args})
	if err != nil {
		return "", err
	}
	return formatMCPResult(raw), nil
}

func formatMCPResult(raw json.RawMessage) string {
	var res map[string]any
	if json.Unmarshal(raw, &res) != nil {
		return string(raw)
	}
	var parts []string
	items, _ := res["content"].([]any)
	for _, it := range items {
		item, ok := it.(map[string]any)
		if !ok {
			continue
		}
		switch item["type"] {
		case "text":
			s, _ := item["text"].(string)
			parts = append(parts, s)
		case "image", "audio":
			data, _ := item["data"].(string)
			mime, _ := item["mimeType"].(string)
			if mime == "" {
				mime = "unknown type"
			}
			parts = append(parts, fmt.Sprintf("[%s omitted: %s, about %d bytes]", item["type"], mime, len(data)*3/4))
		case "resource":
			r, _ := item["resource"].(map[string]any)
			if t, ok := r["text"].(string); ok {
				parts = append(parts, t)
			} else {
				parts = append(parts, fmt.Sprintf("[resource: %v]", r["uri"]))
			}
		case "resource_link":
			parts = append(parts, fmt.Sprintf("[resource link: %v]", item["uri"]))
		default:
			b, _ := json.Marshal(item)
			parts = append(parts, string(b))
		}
	}
	if len(parts) == 0 && res["structuredContent"] != nil {
		b, _ := json.Marshal(res["structuredContent"])
		parts = append(parts, string(b))
	}
	text := "(no content)"
	if len(parts) > 0 {
		text = strings.Join(parts, "\n")
	}
	if isErr, _ := res["isError"].(bool); isErr {
		return "ERROR: " + text
	}
	return text
}

func (c *MCPClient) Dead() <-chan struct{} { return c.dead }

func (c *MCPClient) Close() {
	c.stdin.Close()
	select {
	case <-c.dead:
	case <-time.After(3 * time.Second):
		c.cmd.Process.Kill()
	}
}

// tailBuffer keeps the last lines of a stream (the server's stderr) and
// copies everything to a log.
type tailBuffer struct {
	mu    sync.Mutex
	lines []string
	part  string
	max   int
	w     io.Writer
}

func (t *tailBuffer) Write(p []byte) (int, error) {
	t.mu.Lock()
	defer t.mu.Unlock()
	if t.w != nil {
		t.w.Write(p)
	}
	s := t.part + string(p)
	parts := strings.Split(s, "\n")
	t.part = parts[len(parts)-1]
	for _, l := range parts[:len(parts)-1] {
		t.lines = append(t.lines, strings.TrimRight(l, "\r"))
	}
	if len(t.lines) > t.max {
		t.lines = t.lines[len(t.lines)-t.max:]
	}
	return len(p), nil
}

func (t *tailBuffer) String() string {
	t.mu.Lock()
	defer t.mu.Unlock()
	n := len(t.lines)
	if n > 8 {
		n = 8
	}
	return strings.Join(t.lines[len(t.lines)-n:], "\n")
}
