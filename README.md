# SLOPTICOPTER

A local LLM agent that organizes a folder tree far larger than its context
window, then copies the tree into the layout it decided on. The source is
never modified.

One Windows program. It is the agent's harness and its window: it runs the
agent loop against your model server, and runs the file-sorter MCP server
(`MCP/`, Python) as the agent's tools.

## Build

Go 1.26+.

```powershell
go build -ldflags "-H windowsgui -s -w" -o Slopticopter.exe .
```

The MCP server's source is embedded in the exe. On first use it is unpacked
to `%LOCALAPPDATA%\Slopticopter\server\`, and uv installs Python and its
packages there. uv, xberg and exiftool are taken from PATH if present, else
downloaded at pinned versions and checked against SHA-256 hashes
(`server.go`): uv (MIT/Apache-2.0), xberg's no-GPL/LGPL build (MIT),
exiftool (Perl's terms).

You need an OpenAI-compatible model server (KoboldCpp, llama.cpp, ...). The
same model describes images, so it should be able to see them.

## Use

Run `Slopticopter.exe`. The first run adds it to the Start menu. It opens as
its own window (Edge, Chrome or Brave in app mode).

 - choose a folder; it is listed and indexed (seconds)
 - type notes for the agent if you like, then **Start**
 - **Pause** stops mid-thought (the partial reply is dropped) or after the
   current tool call; **Resume** carries on
 - a message typed while it works is delivered after its current step; when it
   asks a question, your message is the answer
 - when it finishes a turn, reply or press **Continue**
 - if the model server goes away, it waits and retries (5 s, doubling to
   two minutes) until the server is back
 - closing the window ends the program; everything is saved, and the next
   start opens where it stopped (press Resume)

The window:

 - **Original**: the tree as it is. Green is placed, amber partly placed, ● the
   agent looked here, → where most of a folder is going
 - **Proposed**: the tree the rules build right now, with how many files
   are not yet placed
 - click a folder in either tree: what is in it, what extraction learned about
   its files, every survey/inspect/assign the agent ran there and the
   reasoning that led to it, the rules made there, where its files go (or,
   for a proposed folder, where they come from)
 - **Agent**: its thinking (grey) and words (white), live, and every tool
   call; the rotor in the corner turns while the model generates
 - **Build copy**: a dry run first (shape, problems, space), then the copy
   into `<folder>.Organized`. Never overwrites; running it again skips what is
   already there; a manifest CSV records every file

## What the model sees

The same as under pshagent, the harness the proof of concept ran in:
pshagent's system prompt, built the same way, then the project instructions;
the MCP server's tools as `[MCP file-sorter] ...` with their schemas as the
server sends them; `ask_user`; and pshagent's context line on the newest
message. pshagent's own file tools (read, glob, shell, ...) are not offered,
which is what disabling them in pshagent does. Settings → *Show the prompt
and tools* shows exactly what is sent.

The instructions come from the first of: `AGENTS.md` in the folder being
sorted (as pshagent read it), `%APPDATA%\Slopticopter\AGENTS.md`, or
`MCP/prompts/AGENTS.md`.

When the context window passes 85% (Settings), the agent starts a clean
conversation with the same prompt and first message. The index holds every
decision, so nothing is lost.

## Where things live

Nothing is written into the folder being organized.

 - `%APPDATA%\Slopticopter\config.json`: settings (also in the window)
 - `%LOCALAPPDATA%\Slopticopter\trees\<name>-<hash>\`, per folder:
   `file_index.duckdb` (the server's index: inventory, rules, what it learned),
   `conversation.json`, `events.jsonl` (everything that happened, append-only),
   `inventory.csv`, `server.log`
 - `%LOCALAPPDATA%\Slopticopter\bin\`, `server\`: downloaded tools, the
   unpacked server
 - `SLOPTICOPTER_HOME` puts all of it under one folder instead (for testing)

## The MCP server

`MCP/` is the file-sorter server, usable on its own from any MCP client; see
`MCP/README.md`. Slopticopter runs it with `FIDX_DB` and `FIDX_SOURCE_ROOT`
pointing at the state folder and the tree, and ingests its own file listing
(Everything isn't needed). With `FIDX_UI=1` the server also offers four
`ui_*` tools for the window (the plan, per-folder facts, the estimate, the
plan CSV); Slopticopter never passes those to the model.

Developer overrides in `config.json`: `server_project` (run a server checkout
instead of the embedded copy), `uv`, `xberg`, `exiftool` (tool paths).
