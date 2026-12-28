package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"
)

// OpenAI-compatible chat client. Streams so the GUI can show the model
// thinking; otherwise the request is the one pshagent sends. Every way the
// server can fail -- refused, 5xx, a stream cut off, minutes of silence -- is
// errServerDown, which the agent answers by waiting and sending the same
// request again.

var errServerDown = errors.New("server down")

type requestError struct{ msg string } // the server answered and said no (4xx)

func (e *requestError) Error() string { return e.msg }

type LLM struct {
	BaseURL string
	APIKey  string
	Idle    time.Duration // silence that counts as a dead stream
}

func normalizeBaseURL(u string) string {
	u = strings.TrimRight(strings.TrimSpace(u), "/")
	if u == "" {
		return u
	}
	if !strings.Contains(u, "://") {
		u = "http://" + u
	}
	if !strings.HasSuffix(u, "/v1") {
		u += "/v1"
	}
	return u
}

func (l *LLM) root() string { return strings.TrimSuffix(l.BaseURL, "/v1") }

func (l *LLM) do(ctx context.Context, method, url string, body any) (*http.Response, error) {
	var rd io.Reader
	if body != nil {
		b, err := json.Marshal(body)
		if err != nil {
			return nil, err
		}
		rd = bytes.NewReader(b)
	}
	req, err := http.NewRequestWithContext(ctx, method, url, rd)
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+l.APIKey)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		return nil, fmt.Errorf("%w: %v", errServerDown, err)
	}
	if resp.StatusCode >= 500 {
		b, _ := io.ReadAll(io.LimitReader(resp.Body, 2000))
		resp.Body.Close()
		return nil, fmt.Errorf("%w: HTTP %d: %s", errServerDown, resp.StatusCode, b)
	}
	if resp.StatusCode >= 400 {
		b, _ := io.ReadAll(io.LimitReader(resp.Body, 4000))
		resp.Body.Close()
		return nil, &requestError{fmt.Sprintf("HTTP %d: %s", resp.StatusCode, b)}
	}
	return resp, nil
}

func (l *LLM) getJSON(ctx context.Context, url string, out any) error {
	ctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	resp, err := l.do(ctx, "GET", url, nil)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	return json.NewDecoder(resp.Body).Decode(out)
}

type ModelInfo struct {
	ID     string `json:"id"`
	Loaded bool   `json:"loaded"`
	NCtx   int    `json:"n_ctx"`
	Vision bool   `json:"vision"`
}

func (l *LLM) Models(ctx context.Context) ([]ModelInfo, error) {
	var body struct {
		Data []struct {
			ID     string `json:"id"`
			Status *struct {
				Value string `json:"value"`
			} `json:"status"`
			Meta struct {
				NCtx int `json:"n_ctx"`
			} `json:"meta"`
			Architecture struct {
				Input []string `json:"input_modalities"`
			} `json:"architecture"`
		} `json:"data"`
	}
	if err := l.getJSON(ctx, l.BaseURL+"/models", &body); err != nil {
		return nil, err
	}
	var out []ModelInfo
	for _, m := range body.Data {
		if m.ID == "" {
			continue
		}
		mi := ModelInfo{ID: m.ID, Loaded: m.Status == nil || m.Status.Value == "loaded", NCtx: m.Meta.NCtx}
		for _, in := range m.Architecture.Input {
			if in == "image" {
				mi.Vision = true
			}
		}
		out = append(out, mi)
	}
	return out, nil
}

// ContextWindow asks the server, the way pshagent's probe_context_window does.
func (l *LLM) ContextWindow(ctx context.Context, model string) int {
	if ms, err := l.Models(ctx); err == nil {
		for _, m := range ms {
			if m.ID == model && m.NCtx > 0 {
				return m.NCtx
			}
		}
	}
	var props struct {
		D struct {
			NCtx int `json:"n_ctx"`
		} `json:"default_generation_settings"`
	}
	if l.getJSON(ctx, l.root()+"/props?model="+model, &props) == nil && props.D.NCtx > 0 {
		return props.D.NCtx
	}
	if l.getJSON(ctx, l.root()+"/props", &props) == nil && props.D.NCtx > 0 {
		return props.D.NCtx
	}
	var kc struct {
		Value int `json:"value"`
	}
	if l.getJSON(ctx, l.root()+"/api/extra/true_max_context_length", &kc) == nil && kc.Value > 0 {
		return kc.Value
	}
	return 0
}

type ToolCall struct {
	ID       string `json:"id"`
	Type     string `json:"type"`
	Function struct {
		Name      string `json:"name"`
		Arguments string `json:"arguments"`
	} `json:"function"`
}

type Turn struct {
	Content      string
	Reasoning    string
	ToolCalls    []ToolCall
	FinishReason string
	Usage        struct {
		PromptTokens     int `json:"prompt_tokens"`
		CompletionTokens int `json:"completion_tokens"`
	}
	TokensPerSec float64
	PromptPerSec float64
}

// Message is the assistant message for history, shaped like pshagent's.
func (t *Turn) Message() Msg {
	m := Msg{Role: "assistant", Reasoning: t.Reasoning, ToolCalls: t.ToolCalls}
	if t.Content != "" {
		c := t.Content
		m.Content = &c
	}
	return m
}

// Msg is one chat message. It marshals with pshagent's key order for each
// role, since the chat template sees messages in the order they are sent.
type Msg struct {
	Role       string     `json:"role"`
	Content    *string    `json:"content"`
	Reasoning  string     `json:"reasoning_content,omitempty"`
	ToolCalls  []ToolCall `json:"tool_calls,omitempty"`
	ToolCallID string     `json:"tool_call_id,omitempty"`
}

func text(s string) *string { return &s }

func (m Msg) MarshalJSON() ([]byte, error) {
	var b bytes.Buffer
	field := func(k string, v any) {
		if b.Len() > 1 {
			b.WriteByte(',')
		}
		kb, _ := json.Marshal(k)
		vb, _ := json.Marshal(v)
		b.Write(kb)
		b.WriteByte(':')
		b.Write(vb)
	}
	b.WriteByte('{')
	field("role", m.Role)
	if m.Role == "tool" {
		field("tool_call_id", m.ToolCallID)
		field("content", m.Content)
	} else {
		field("content", m.Content)
		if m.Reasoning != "" {
			field("reasoning_content", m.Reasoning)
		}
		if len(m.ToolCalls) > 0 {
			field("tool_calls", m.ToolCalls)
		}
	}
	b.WriteByte('}')
	return b.Bytes(), nil
}

func (m Msg) Text() string {
	if m.Content == nil {
		return ""
	}
	return *m.Content
}

// Stream sends one chat completion and calls onDelta("reasoning"|"content", text)
// as tokens arrive.
func (l *LLM) Stream(ctx context.Context, payload map[string]any, onDelta func(kind, text string)) (*Turn, error) {
	p := make(map[string]any, len(payload)+2)
	for k, v := range payload {
		p[k] = v
	}
	p["stream"] = true
	p["stream_options"] = map[string]any{"include_usage": true}

	parent := ctx
	ctx, cancel := context.WithCancel(parent)
	defer cancel()
	// Silence watchdog: KoboldCpp sends ": keep-alive" lines while it works,
	// so any byte at all resets it.
	alive := make(chan struct{}, 1)
	go func() {
		t := time.NewTimer(l.Idle)
		defer t.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-alive:
				if !t.Stop() {
					<-t.C
				}
				t.Reset(l.Idle)
			case <-t.C:
				cancel()
				return
			}
		}
	}()

	resp, err := l.do(ctx, "POST", l.BaseURL+"/chat/completions", p)
	if err != nil {
		if parent.Err() != nil {
			return nil, context.Canceled
		}
		return nil, err
	}
	defer resp.Body.Close()

	turn := &Turn{}
	calls := map[int]*ToolCall{}
	order := []int{}
	finished := false
	br := bufio.NewReaderSize(resp.Body, 1<<16)
	for {
		line, rerr := br.ReadString('\n')
		if len(line) > 0 {
			select {
			case alive <- struct{}{}:
			default:
			}
		}
		line = strings.TrimSpace(line)
		if strings.HasPrefix(line, "data:") {
			data := strings.TrimSpace(line[5:])
			if data == "[DONE]" {
				break
			}
			var chunk struct {
				Choices []struct {
					Delta struct {
						Content          string `json:"content"`
						ReasoningContent string `json:"reasoning_content"`
						Reasoning        string `json:"reasoning"`
						ToolCalls        []struct {
							Index    int    `json:"index"`
							ID       string `json:"id"`
							Function struct {
								Name      string `json:"name"`
								Arguments string `json:"arguments"`
							} `json:"function"`
						} `json:"tool_calls"`
					} `json:"delta"`
					FinishReason *string `json:"finish_reason"`
				} `json:"choices"`
				Usage *struct {
					PromptTokens     int `json:"prompt_tokens"`
					CompletionTokens int `json:"completion_tokens"`
				} `json:"usage"`
				Timings *struct {
					Predicted float64 `json:"predicted_per_second"`
					Prompt    float64 `json:"prompt_per_second"`
				} `json:"timings"`
			}
			if json.Unmarshal([]byte(data), &chunk) == nil {
				if chunk.Usage != nil {
					turn.Usage.PromptTokens = chunk.Usage.PromptTokens
					turn.Usage.CompletionTokens = chunk.Usage.CompletionTokens
				}
				if chunk.Timings != nil {
					turn.TokensPerSec = chunk.Timings.Predicted
					turn.PromptPerSec = chunk.Timings.Prompt
				}
				for _, ch := range chunk.Choices {
					d := ch.Delta
					r := d.ReasoningContent
					if r == "" {
						r = d.Reasoning
					}
					if r != "" {
						turn.Reasoning += r
						onDelta("reasoning", r)
					}
					if d.Content != "" {
						turn.Content += d.Content
						onDelta("content", d.Content)
					}
					for _, tc := range d.ToolCalls {
						slot := calls[tc.Index]
						if slot == nil {
							slot = &ToolCall{Type: "function"}
							calls[tc.Index] = slot
							order = append(order, tc.Index)
							onDelta("tool", "")
						}
						if tc.ID != "" {
							slot.ID = tc.ID
						}
						slot.Function.Name += tc.Function.Name
						slot.Function.Arguments += tc.Function.Arguments
					}
					if ch.FinishReason != nil && *ch.FinishReason != "" {
						turn.FinishReason = *ch.FinishReason
						finished = true
					}
				}
			}
		}
		if rerr != nil {
			if ctx.Err() != nil {
				if parent.Err() != nil {
					return nil, context.Canceled
				}
				return nil, fmt.Errorf("%w: no data for %s", errServerDown, l.Idle)
			}
			if rerr == io.EOF && finished {
				break
			}
			return nil, fmt.Errorf("%w: stream broke: %v", errServerDown, rerr)
		}
	}
	if !finished {
		return nil, fmt.Errorf("%w: stream ended before the model finished", errServerDown)
	}
	for i, idx := range order {
		tc := calls[idx]
		if tc.ID == "" {
			tc.ID = fmt.Sprintf("call_%d", i)
		}
		if tc.Function.Arguments == "" {
			tc.Function.Arguments = "{}"
		}
		turn.ToolCalls = append(turn.ToolCalls, *tc)
	}
	return turn, nil
}
