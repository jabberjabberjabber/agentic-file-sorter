# AGENTIC FILE SORTER

An MCP server that lets a local LLM agent organize a directory tree far larger
than its context window, then copies the tree into the layout it decided on.

Built for Windows, where [Everything](https://www.voidtools.com/)'s `es.exe`
turns a full inventory of a large tree into a millisecond query instead of a
disk crawl.

## How it works

The agent never sees the file list. It gets aggregates, samples and patterns,
and writes decisions as rules.

 - `es.exe` exports an inventory on the first tool call; it is loaded into `<tree>/index/file_index.duckdb`
 - The index lives inside the tree it describes, so switching trees is `cd`, not a config edit
 - The agent surveys, samples and assigns until every file is placed
 - `export` turns the rules into a plan CSV: one row per file, with its destination
 - `build_mirror.py` copies the tree into that layout; the source is never modified

## Tools

`survey` looks at the archive without reading any file. Free.
 - eight views: `tree`, `gaps`, `files`, `families`, `bursts`, `dupes`, `clusters`, `rules`
 - `families` finds filename families (`DSC_0032`, `page835`) and hands back a ready glob
 - `bursts` groups files written in the same hour: usually one download, scan batch or export
 - `dupes` finds same name and size, plus whole folders with identical contents
 - `clusters` groups inspected files by meaning using embeddings

`inspect` samples the contents of a folder or pattern.
 - returns a sample spread across subfolders and dates, never the whole population
 - text and keywords for every sampled file; embedded tags for photos, audio and video
 - escalates to the model only where that was not enough, at most `max_model_calls` times
 - says whether the sample agrees with itself, which is how you spot a container

`assign` places files with a pattern. The only way anything is placed.
 - takes a glob (`'Old Drive/**'`, `'**/*.iso'`, `'scans/IMG_{01,02}*'`), `re:<regex>`, or a cluster
 - destinations are shortcuts (`@tax`, `@tax/2014`); redefining one moves everything filed under it
 - `exclude` carves holes; `preview=True` shows the effect without committing
 - overlaps resolve themselves and order does not matter: higher `priority`, then the deeper
   folder, then the more literal pattern (`*.pdf` beats `*`), then the newer rule

Every response ends with where the job stands, so nothing depends on the model
remembering state.

## Mirror

`scripts/build_mirror.py` copies the indexed tree into `<source>.Organized`.
Standard library only.

 - dry run by default: the plan's shape, every problem found, space needed
 - `--apply` to copy, `--verify` to compare SHA-256 of every file against its source
 - `--prune` deletes mirror files the current plan no longer places
 - copies, never moves; never overwrites; writes to `.partial` and renames when complete
 - skips files already in the mirror, so an interrupted run resumes by re-running
 - every outcome recorded in a manifest CSV
 - unassigned files go to `_Unassigned/` keeping their original structure
 - destinations that are absolute, escape the mirror, or are invalid on Windows are
   diverted to `_Unassigned/` with the reason printed

## Requirements

 - Python 3.11+ and [uv](https://docs.astral.sh/uv/)
 - [Everything](https://www.voidtools.com/) with `es.exe` on PATH
 - [exiftool](https://exiftool.org/) for media metadata
 - [xberg](https://pypi.org/project/xberg/) for text extraction, keywords and embeddings
 - A local OpenAI-compatible endpoint (llama.cpp, KoboldCpp, Ollama, vLLM, LM Studio)

```bash
uv sync                      # core
uv sync --extra images       # + pillow, to downscale images before the vision path
xberg cache warm --embedding-model balanced
```

## Configuration

One client entry serves every tree. See `mcp.json`.

```json
{
  "mcpServers": {
    "agentic-file-sorter": {
      "command": "uv",
      "args": ["run", "--project", "C:/path/to/agentic-file-sorter", "agentic-file-sorter"],
      "env": { "FIDX_ES": "C:/tools/es.exe", "FIDX_EXIFTOOL": "C:/tools/exiftool.exe" }
    }
  }
}
```

Every `FIDX_*` variable is optional.
 - `FIDX_ES`, `FIDX_EXIFTOOL`, `FIDX_XBERG` are where those binaries live
 - `FIDX_VISION_URL` and `FIDX_VISION_MODEL` are the endpoint used for file descriptions
 - `FIDX_KEYWORD_ALGO` is `yake` or `rake`; `FIDX_EMBED_PRESET` is the xberg embedding preset
 - `FIDX_MAX_ROWS` caps row-returning queries; `FIDX_BUDGET_EXTRACT` is a soft budget that
   reports overage rather than blocking
 - `cwd`, `FIDX_DB` and `FIDX_SOURCE_ROOT` are deliberately absent from the example: each
   works as an override, and each welds one server to one tree

The source root is a hard boundary; extraction refuses paths outside it.

## Running a sort

```powershell
# the agent reads its prompt from the directory it starts in
Copy-Item prompts\AGENTS.md E:\Unsorted\

cd E:\Unsorted
python C:\path\to\pshagent.py

# when coverage is 100%, quit the agent: it holds the index open
python C:\path\to\agentic-file-sorter\scripts\build_mirror.py E:/Unsorted
python C:\path\to\agentic-file-sorter\scripts\build_mirror.py E:/Unsorted --apply
```

Before building the mirror, ask the agent for `survey(view='rules')` and
`survey(view='dupes')`, and look at what ended up in `@unsorted`.

## Use with pshagent

Developed against [pshagent](https://github.com/jabberjabberjabber/pshagent), which runs local MCP servers over stdio and
relays remaining context to the model. Any MCP client works.
