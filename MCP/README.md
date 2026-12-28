# Agentic File Sorter

Point a local LLM agent at a few hundred thousand files it will never fit in
its context, and get back a folder tree a person can actually browse.

The agent never sees the file list. It works through an MCP server that answers
in aggregates, stores decisions as rules rather than rows, and reports where
the job stands on every call. A separate script then copies the tree into the
layout those rules describe. The source is never modified.

Built for Windows, where `es.exe` makes a full inventory of a large tree a
millisecond query instead of a disk crawl. Works anywhere, more slowly, with a
hand-made inventory CSV.

## How it fits together

```
  Everything index  --es.exe-->  inventory CSV  -->  DuckDB index
                                                        |
                        survey / inspect / assign  <-- MCP server --> agent
                                                        |
                                               export plan CSV
                                                        |
                                          build_mirror.py --apply
                                                        |
                                        <source>.Organized/   (copies)
```

1. The first tool call on a tree with no index builds one: `es.exe` exports the
   inventory, which is loaded into `<tree>/index/file_index.duckdb`.
2. The agent surveys, samples and assigns until coverage is 100%.
3. `export` turns the rules into a plan: one row per file, with its destination.
4. `build_mirror.py` copies the files into that layout.

## Requirements

- Python 3.11+ and [uv](https://docs.astral.sh/uv/)
- [Everything](https://www.voidtools.com/) with its CLI, `es.exe`, for indexing
- [exiftool](https://exiftool.org/) for media metadata
- [xberg](https://github.com/jabberjabberjabber/xberg) for text extraction, keywords and embeddings
- A local OpenAI-compatible endpoint (llama.cpp, KoboldCpp, Ollama, vLLM, LM Studio)
- An MCP client. [pshagent](https://github.com/jabberjabberjabber/pshagent) is the
  one this was developed against; anything that speaks MCP works.

```bash
uv sync                      # core
uv sync --extra images       # + pillow, to downscale images before the vision path
xberg cache warm --embedding-model balanced
```

## Client configuration

One entry serves every tree. See `mcp.json` for a copyable example.

```json
{
  "mcpServers": {
    "file-sorter": {
      "command": "uv",
      "args": ["run", "--project", "C:/Users/You/Documents/GitHub/agentic-file-sorter", "agentic-file-sorter"],
      "env": { "FIDX_ES": "C:/tools/es.exe", "FIDX_EXIFTOOL": "C:/tools/exiftool.exe" }
    }
  }
}
```

The server indexes **the directory it was started in** and keeps that tree's
index inside it, so switching trees is `cd`, not a config edit.

| started in | indexes | index lives at |
|---|---|---|
| `E:/photos` | `E:/photos` | `E:/photos/index/file_index.duckdb` |
| `E:/Documents_DT` | `E:/Documents_DT` | `E:/Documents_DT/index/file_index.duckdb` |

Three things are deliberately absent from that config: **`cwd`**, **`FIDX_DB`**
and **`FIDX_SOURCE_ROOT`**. Each still works as an override, and each welds one
server to one tree. Only machine-wide settings — where `es.exe` lives, which
model to call — belong in `env`.

The root is also a hard boundary: extraction refuses paths outside it.

## Running a sort

```powershell
$repo = "C:\Users\You\Documents\GitHub\agentic-file-sorter"

# 1. Put the agent prompt where the agent will look for it
Copy-Item "$repo\prompts\AGENTS.md" E:\Documents_DT\

# 2. Start the agent in the tree to be sorted; its first tool call builds the index
cd E:\Documents_DT
python C:\path\to\pshagent.py

# 3. When coverage is 100%, review and then build the mirror.
#    Quit the agent first: it holds the index open.
python "$repo\scripts\build_mirror.py" E:/Documents_DT           # dry run
python "$repo\scripts\build_mirror.py" E:/Documents_DT --apply
```

Before building the mirror, it is worth asking the agent for
`survey(view='rules')` and `survey(view='dupes')`, and looking at what ended up
in `@unsorted`.

## Tools

| Tool | Purpose |
|---|---|
| `survey` | Look at the archive without reading any file. Free. |
| `inspect` | Sample the contents of a folder or pattern, and say whether they agree. |
| `assign` | Place files with a pattern. The only way anything is placed. |

`survey` has eight views: `tree` (child folders with counts, bytes, extension
mix, date span, project markers), `gaps` (folders still holding unassigned
files), `files`, `families` (filename families like `DSC_0032`, with a ready
glob), `bursts` (files written in the same hour — usually one download or scan
batch), `dupes` (same name and size, plus folders with identical contents),
`clusters` (inspected files grouped by meaning, via embeddings) and `rules`.

`assign` takes a glob (`'Old Drive/**'`, `'**/*.iso'`, `'scans/IMG_{01,02}*'`),
a regex (`re:...`), or a cluster from `survey`. Destinations are shortcuts
(`@tax`, `@tax/2014`) that expand to paths, so redefining a shortcut moves
everything filed under it. `exclude` carves holes. `preview=True` shows the
effect without committing.

Rules overlap freely and order does not matter. The strongest rule owns a file:
higher `priority`, then the deeper folder, then the more literal pattern within
that folder (`*.pdf` beats `*`), then the newer rule.

## Command line

Not every step belongs in a tool the model can call.

```bash
# Re-ingest an inventory CSV by hand (the server does this itself on first use)
uv run agentic-file-sorter ingest inventory.csv [--replace]

# Export the plan: path, size, new_path, rule
uv run agentic-file-sorter export plan.csv
```

### build_mirror.py

Copies the indexed tree into `<source>.Organized`. Standard library only.

| Flag | Effect |
|---|---|
| *(none)* | Dry run: the plan's shape, every problem found, space needed |
| `--apply` | Copy |
| `--dest PATH` | Mirror somewhere other than `<source>.Organized` |
| `--plan FILE` | Use a plan exported earlier instead of exporting now |
| `--verify` | Compare SHA-256 of every copy against its source |
| `--prune` | With `--apply`, delete mirror files this plan no longer places |

It copies rather than moves, never overwrites, writes each file to a `.partial`
name and renames it when complete, skips files already in the mirror so an
interrupted run resumes by re-running, records every outcome in a manifest CSV,
and sends files the index left unassigned to `_Unassigned/` keeping their
original structure. Destinations that are absolute, escape the mirror, or are
invalid on Windows are diverted to `_Unassigned/` with the reason printed.

## Why it is shaped this way

Each of these is a response to an observed failure in a real run.

**No SQL crosses the boundary.** An earlier run spent about a dozen round trips
discovering that `startswith` isn't a DuckDB function, that
`LIKE 'E:\docs\%'` returns nothing because of backslash escaping, and that
`min('Date Modified')` takes the minimum of a string literal. Predicates are
named parameters, values are bound rather than interpolated, and ingest
snake-cases columns and normalises separators so the question never arises.

**Aggregates are the default; rows are capped.** One careless `SELECT *` ends a
131K-token session. Row queries are capped at 200 and say so; anything larger
has to be an aggregate.

**Extraction reports evidence, not verdicts.** An earlier investigator prompt
asked "does this form its own unit?", so it answered — and the coordinator,
having nothing left to do, pasted the answer. The evidence schema has no field
for grouping. The vision model is told that the tree is not visible to it and
the judgement is not its own.

**Decisions are rules, not rows.** A prior run encoded eleven roots into one
hand-written `CASE WHEN instr(...)` expression: not incremental, not diffable,
impossible to revise when the user objected to one of them. A rule costs about
30 tokens instead of listing 1,900 paths, and the server resolves overlaps.

**Specificity counts the whole pattern.** It once counted only the literal text
before the first wildcard, so `*` and `*.pdf` in one folder tied and the newer
rule won. An agent watched a catch-all take 94 PDFs out of the folder it had
just filed them into, and spent most of its remaining context working out why.
Literal characters after the wildcard now break the tie.

**The mirror is a copy.** The index is an opinion until something acts on it.
Acting by copying means a bad result costs disk space, not data.

## Repository layout

```
src/agentic_file_sorter/  the MCP server
  server.py               tools, rule resolution, ingest/export CLI
  db.py                   DuckDB schema, path normalisation
  extract.py              xberg, exiftool, embeddings, the vision path
  config.py               FIDX_* settings; all optional
scripts/
  build_mirror.py         copy the tree into the planned layout
  move_by_index.py        older in-place mover, kept for reference
prompts/
  AGENTS.md               the agent prompt: copy into the tree being sorted
mcp.json                  example client configuration
```

One name throughout: the distribution, the console script and the MCP server
entry are all `agentic-file-sorter`; the importable package is
`agentic_file_sorter`.

## Configuration reference

Every `FIDX_*` variable is optional.

| Variable | Default | Purpose |
|---|---|---|
| `FIDX_ES` | `es.exe` | Everything CLI, used to build the inventory |
| `FIDX_ES_TIMEOUT` | `600` | Seconds allowed for the inventory export |
| `FIDX_EXIFTOOL` | `exiftool` | Media metadata |
| `FIDX_XBERG` | `xberg` | xberg CLI, used for embeddings |
| `FIDX_VISION_URL` | `http://127.0.0.1:5002/v1` | OpenAI-compatible endpoint for descriptions |
| `FIDX_VISION_MODEL` | `Qwen3.5-2B` | Model name at that endpoint |
| `FIDX_KEYWORD_ALGO` | `yake` | `yake` or `rake` |
| `FIDX_EMBED_PRESET` | `balanced` | xberg embedding preset, for clustering |
| `FIDX_MAX_ROWS` | `200` | Hard cap on row-returning queries |
| `FIDX_BUDGET_EXTRACT` | `10000` | Soft budget; overage is reported, not blocked |
| `FIDX_DB` | `<tree>/index/file_index.duckdb` | Override the index location |
| `FIDX_SOURCE_ROOT` | the invocation directory | Override the tree being indexed |
