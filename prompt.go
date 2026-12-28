package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"unicode/utf8"
)

// The model sees what it saw under pshagent: the same system prompt, built
// the same way, and the MCP server's tools with pshagent's "[MCP <server>]"
// prefix. Only the built-in tools differ: pshagent's file tools are not
// offered, which pshagent itself does with /tools off. ask_user is kept and
// answered from the window.

// Tool entries keep pshagent's key order: chat templates render them as
// JSON in the order received, so order is part of the prompt.
type toolDef struct {
	Type     string `json:"type"`
	Function struct {
		Name        string          `json:"name"`
		Description string          `json:"description"`
		Parameters  json.RawMessage `json:"parameters"`
	} `json:"function"`
}

func newToolDef(name, desc string, params json.RawMessage) toolDef {
	var t toolDef
	t.Type = "function"
	t.Function.Name = name
	t.Function.Description = desc
	t.Function.Parameters = params
	return t
}

var builtinTools = []toolDef{
	newToolDef("ask_user",
		"Ask the user one question and wait for their answer. Call this if you need clarification from the user.",
		json.RawMessage(`{"type": "object", "properties": {"question": {"type": "string", "description": "A clear question to show the user."}}, "required": ["question"], "additionalProperties": false}`)),
}

const maxProjectInstructionChars = 120000

// projectInstructions finds AGENTS.md the way the run would: the tree's own,
// if it has one (pshagent read the working directory's), else the user's copy
// in the config folder, else the one bundled with the server.
func projectInstructions(tree, serverDir string) (text, source string) {
	for _, p := range []string{
		filepath.Join(tree, "AGENTS.md"),
		filepath.Join(tree, "CLAUDE.md"),
		filepath.Join(configDir(), "AGENTS.md"),
		filepath.Join(serverDir, "prompts", "AGENTS.md"),
	} {
		b, err := os.ReadFile(p)
		if err != nil {
			continue
		}
		b = bytes.TrimPrefix(b, []byte("\xef\xbb\xbf"))
		if strings.TrimSpace(string(b)) != "" {
			return string(b), p
		}
	}
	return "", ""
}

func systemPrompt(tree, instructions string) string {
	names := make([]string, 0, len(builtinTools))
	for _, t := range builtinTools {
		names = append(names, t.Function.Name)
	}
	intro := "No built-in tools are enabled."
	if len(names) > 0 {
		intro = "Available built-in tools: " + strings.Join(names, ", ") + "."
	}
	rules := []string{
		"Use tools when needed instead of pretending an action happened.",
		"Prefer the most specific available tool.",
		"Use ask_user when you need an answer from the user before proceeding.",
		"Never claim a tool succeeded unless you received a successful tool result.",
		"If a tool result ends with a truncation marker, do not treat it as complete; make narrower follow-up calls to retrieve what you still need.",
		"Keep tool calls simple and make only the calls necessary for the user's request.",
		"Paths may be relative or absolute. Relative paths are relative to the current working directory.",
		fmt.Sprintf("The current working directory is %s.", tree),
		"After finishing tool use, briefly tell the user what was done.",
	}
	var b strings.Builder
	b.WriteString("You are a small, careful local computer assistant running on Windows.\n")
	b.WriteString(intro + " Tools from local MCP servers may also be available; their descriptions start with [MCP <server>].\n\nRules:\n")
	for _, r := range rules {
		b.WriteString("- " + r + "\n")
	}
	if strings.TrimSpace(instructions) != "" {
		if utf8.RuneCountInString(instructions) > maxProjectInstructionChars {
			instructions = string([]rune(instructions)[:maxProjectInstructionChars]) +
				"\n[AGENTS.md truncated; read the file for the remaining instructions.]"
		}
		b.WriteString(fmt.Sprintf("\nProject instructions from %s:\n", filepath.Join(tree, "AGENTS.md")))
		b.WriteString("Follow these instructions when working in this project.\n\n")
		b.WriteString(instructions + "\n")
	}
	return b.String()
}

// MCPTool is one entry of tools/list, its schema kept byte for byte.
type MCPTool struct {
	Name        string          `json:"name"`
	Description string          `json:"description"`
	InputSchema json.RawMessage `json:"inputSchema"`
}

// mcpToolDefs turns the server's tools into OpenAI tool entries, as
// pshagent's tool_definitions does. Tools named ui_* are the GUI's and never
// reach the model.
func mcpToolDefs(server string, tools []MCPTool) []toolDef {
	var out []toolDef
	for _, t := range tools {
		if t.Name == "" || strings.HasPrefix(t.Name, "ui_") {
			continue
		}
		params := t.InputSchema
		if len(params) == 0 || params[0] != '{' {
			params = json.RawMessage(`{"type": "object", "properties": {}}`)
		}
		out = append(out, newToolDef(t.Name,
			strings.TrimSpace(fmt.Sprintf("[MCP %s] %s", server, t.Description)), params))
	}
	return out
}

const maxToolResultChars = 24000

// limitText bounds a tool result exactly as pshagent's limit_text does.
func limitText(text, label string) string {
	n := utf8.RuneCountInString(text)
	if n <= maxToolResultChars {
		return text
	}
	marker := fmt.Sprintf("\n...[truncated; %d total %s characters]", n, label)
	r := []rune(text)
	return string(r[:maxToolResultChars-utf8.RuneCountInString(marker)]) + marker
}

// contextNote is the line pshagent appends to the newest message before each
// request.
func contextNote(used int, exact bool, window int) string {
	about := ""
	if !exact {
		about = "about "
	}
	var d string
	if window <= 0 {
		d = fmt.Sprintf("%s%s tokens used (context size unknown)", about, commas(used))
	} else {
		remaining := max(window-used, 0)
		d = fmt.Sprintf("%s%s of %s tokens used (%d%%), %s%s remaining",
			about, commas(used), commas(window), 100*used/window, about, commas(remaining))
	}
	text := "[pshagent context: " + d + ".]"
	if window > 0 && float64(window-used) < float64(window)*0.15 {
		text += " [Context is nearly full: finish the current step, record what matters, " +
			"keep tool output small, and tell the user so they can /compact.]"
	}
	return text
}

func commas(n int) string {
	s := fmt.Sprint(n)
	neg := strings.HasPrefix(s, "-")
	s = strings.TrimPrefix(s, "-")
	var b strings.Builder
	for i, c := range s {
		if i > 0 && (len(s)-i)%3 == 0 {
			b.WriteByte(',')
		}
		b.WriteRune(c)
	}
	if neg {
		return "-" + b.String()
	}
	return b.String()
}
