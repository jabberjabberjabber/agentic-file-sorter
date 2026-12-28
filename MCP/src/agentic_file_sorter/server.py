"""agentic-file-sorter

Three tools:
    survey   look at the archive without reading files (free)
    inspect  look inside a sample of files (cheap, escalates to the model only when needed)
    assign   decide where files go

Decisions are stored as RULES, not file rows. A rule is a glob (or regex, or a
cluster from survey), optional exclusions, and a destination. Where rules
overlap, the strongest wins: higher priority, then the longer literal prefix
(deeper folder), then more literal characters after it ('*.pdf' beats '*'),
then the newer rule. "This tree, except these subtrees" is
therefore just several assigns, and the server resolves the overlap.

Every response carries a `job` block (where you are, shortcuts), so nothing
depends on the model remembering state. Progress is reported only by survey,
as a rough `estimate`: a coverage figure on every call read as a finish line.

The first tool call on a tree with no index builds one with es.exe (Everything)
and keeps the inventory CSV next to the db. Re-ingest and export are
command-line steps, not tools:
    python -m <package>.server ingest inventory.csv [--replace]
    python -m <package>.server export plan.csv
"""

from __future__ import annotations

import csv
import functools
import hashlib
import json
import math
import os
import posixpath
import re
import subprocess
import sys
import tempfile
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer

from .config import CONFIG
from .db import (
    budget_block,
    bump,
    connect,
    in_scope,
    key,
    norm,
    prefix_key,
    rows_to_dicts,
    snake,
    split_path,
)
from .extract import (
    EXIFTOOL,
    IMAGE_EXT,
    VISION_EXT,
    EXIF_TAGS,
    IMAGE_TEXT_TAGS,
    described_by_metadata,
    XBERG_EXT,
    XbergUnavailable,
    cosine_clusters,
    embed_texts,
    evidence_from_image,
    evidence_from_text,
    guess_doc_type,
    run_async,
    xberg_chunked,
    xberg_with_ocr_retry,
)

mcp = MCPServer("file-sorter")

# Seeded on first run. Edit freely; rules store the shortcut, not the expansion,
# so redefining a shortcut moves everything that uses it.
DEFAULT_ALIASES = {
    "docs": "Documents",
    "personal": "Documents/Personal",
    "fin": "Documents/Personal/Finances",
    "tax": "Documents/Personal/Finances/Taxes",
    "medical": "Documents/Personal/Medical",
    "legal": "Documents/Personal/Legal",
    "work": "Documents/Work",
    "ref": "Documents/Reference",
    "books": "Documents/Reference/Books",
    "manuals": "Documents/Reference/Manuals",
    "proj": "Projects",
    "photos": "Media/Photos",
    "video": "Media/Video",
    "music": "Media/Music",
    "audio": "Media/Audio",
    "nobackup": "_NoBackup",
    "installers": "_NoBackup/Installers",
    "build": "_NoBackup/Build Artifacts",
    "dup": "_NoBackup/Duplicates",
    "sys": "_NoBackup/System"
}

MEDIA_TAGS = ("Model", "Make", "DateTimeOriginal", "CreateDate", "Title", "Artist",
              "Album", "Author", "Duration", "ImageSize", "PageCount")

# ============================================================== plumbing

_SCHEMA_READY = False
_INDEX_READY = False
_BUILD_ERROR: str | None = None
_RERANK_NOTE: str | None = None


def db(autobuild: bool = True):
    global _SCHEMA_READY
    con = connect()
    if not _SCHEMA_READY:
        con.execute("CREATE SEQUENCE IF NOT EXISTS rule_seq START 1")
        con.execute(
            "CREATE TABLE IF NOT EXISTS rules ("
            " rule_id INTEGER PRIMARY KEY, match TEXT, signature TEXT, compiled TEXT,"
            " base TEXT, excl_src TEXT, dest TEXT, why TEXT, priority INTEGER,"
            " spec INTEGER, active BOOLEAN DEFAULT TRUE,"
            " created_at TIMESTAMP DEFAULT current_timestamp)")
        con.execute("CREATE TABLE IF NOT EXISTS aliases (name TEXT PRIMARY KEY, target TEXT)")
        con.execute("CREATE TABLE IF NOT EXISTS session (k TEXT PRIMARY KEY, v TEXT)")
        con.execute("ALTER TABLE files ADD COLUMN IF NOT EXISTS rule_id INTEGER")
        if not con.execute("SELECT count(*) FROM aliases").fetchone()[0]:
            con.executemany("INSERT INTO aliases VALUES (?, ?)", list(DEFAULT_ALIASES.items()))
        if _session_get(con, "spec_version") != SPEC_VERSION:
            _rerank_rules(con)
        _SCHEMA_READY = True
    if autobuild and not _INDEX_READY:
        _ensure_index(con)
    return con


def _ensure_index(con) -> None:
    """No index yet (new db file, or an empty one): build it from Everything.

    es.exe queries the Everything index, so this takes seconds even for a large
    tree. The inventory CSV is kept next to the db for reference. A failure is
    remembered and reported in the job block rather than raised, and retried
    on the next call."""
    global _INDEX_READY, _BUILD_ERROR
    if con.execute("SELECT count(*) FROM files").fetchone()[0]:
        _INDEX_READY = True
        return
    out = CONFIG.db_path.parent / "inventory.csv"
    cmd = [CONFIG.es, "-timeout", "30000", "-path", str(CONFIG.source_root), "/a-d",
           "-export-csv", str(out), "-utf8-bom", "-no-digit-grouping",
           "-size-format", "1", "-date-format", "1",
           "-full-path-and-name", "-size", "-dm", "-dc"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=CONFIG.es_timeout,
                           stdin=subprocess.DEVNULL)
        if r.returncode != 0 or not out.exists():
            raise RuntimeError(f"exit {r.returncode}: {(r.stderr or r.stdout).strip()[:300]}")
        _load_inventory(con, str(out))
        # the index folder lives inside the tree; it is not part of the archive
        con.execute("DELETE FROM files WHERE starts_with(path_key, ?)",
                    [prefix_key(str(CONFIG.db_path.parent))])
    except Exception as e:
        _BUILD_ERROR = (f"could not build index with {CONFIG.es} on {CONFIG.source_root}: "
                        f"{type(e).__name__}: {e}. Is Everything running and indexing "
                        "this volume? Set FIDX_ES if es.exe is not on PATH.")
        return
    _BUILD_ERROR = None
    _INDEX_READY = True


def _rerank_rules(con) -> None:
    """Recompute every rule's specificity under SPEC_VERSION and re-resolve files.

    Before version 2 only the literal prefix counted, so '*' and '*.pdf' in one
    folder tied and the newer rule took the other's files."""
    global _RERANK_NOTE
    rules = con.execute("SELECT rule_id, compiled FROM rules").fetchall()
    for rid, compiled in rules:
        spec = json.loads(compiled)
        spec["main"]["spec"] = _compiled_spec(spec["main"])
        con.execute("UPDATE rules SET spec = ?, compiled = ? WHERE rule_id = ?",
                    [spec["main"]["spec"], json.dumps(spec), rid])
    if rules:
        con.execute("CREATE OR REPLACE TEMP TABLE _before AS SELECT path_key, rule_id FROM files")
        con.execute("CREATE OR REPLACE TEMP TABLE _r AS SELECT path_key FROM files")
        _reresolve(con)
        moved = con.execute(
            "SELECT count(*) FROM files f JOIN _before b USING (path_key) "
            "WHERE f.rule_id IS DISTINCT FROM b.rule_id").fetchone()[0]
        if moved:
            _RERANK_NOTE = (f"Rule ranking was corrected (a pattern like '*.pdf' now beats '*' in "
                            f"the same folder); {moved} files changed rule. Check survey(view='rules').")
    _session_set(con, "spec_version", SPEC_VERSION)


def _next_rule_id(con) -> int:
    """The next free rule_id, read from the table rather than from a sequence.

    DuckDB does not restore a sequence's position when a database is recovered
    from its write-ahead log, but the rows inserted with it do come back. A
    server killed mid-session therefore reopened with rules 1..36 present and
    the sequence back near 1, so every later insert collided with an existing
    primary key: 'Duplicate key "rule_id: 5"'. The table is the only reliable
    record of what has been used."""
    return (con.execute("SELECT coalesce(max(rule_id), 0) FROM rules").fetchone()[0] or 0) + 1


def _session_get(con, k: str, default: str | None = None) -> str | None:
    row = con.execute("SELECT v FROM session WHERE k = ?", [k]).fetchone()
    return row[0] if row else default


def _session_set(con, k: str, v: str) -> None:
    con.execute("INSERT OR REPLACE INTO session VALUES (?, ?)", [k, v])


def _cwd(con) -> str:
    return _session_get(con, "cwd") or norm(str(CONFIG.source_root))


def _rel(p: str, cwd: str) -> str:
    base = cwd.rstrip("/") + "/"
    return p[len(base):] if p.lower().startswith(base.lower()) else p


def _aliases(con) -> dict[str, str]:
    return dict(con.execute("SELECT name, target FROM aliases").fetchall())


def _expand(dest: str, al: dict[str, str]) -> str:
    d = dest.strip().strip("/")
    for _ in range(12):
        if not d.startswith("@"):
            return d
        name, _, rest = d[1:].partition("/")
        if name not in al:
            raise ValueError(f"unknown shortcut @{name}. Known: "
                             + " ".join("@" + k for k in sorted(al)))
        d = al[name].strip("/") + ("/" + rest if rest else "")
    raise ValueError("shortcut refers to itself")


def _job(con) -> dict[str, Any]:
    """Where you are. Says nothing about progress on purpose; see _estimate."""
    cwd = _cwd(con)
    here = con.execute(
        "SELECT count(*) FROM files WHERE rule_id IS NULL AND starts_with(path_key, ?)",
        [prefix_key(cwd)]).fetchone()[0]
    job = {
        "you_are_at": cwd,
        "unassigned_here": here,
        "shortcuts": " ".join("@" + k for k in sorted(_aliases(con))),
    }
    if _BUILD_ERROR:
        job["index_build_error"] = _BUILD_ERROR
    if _RERANK_NOTE:
        job["notice"] = _RERANK_NOTE
    return job


PROGRESS_NOTE = ("This score is based on a heuristic which rates findability.")


def _under(path: str, top: str) -> bool:
    return path.lower() == top.lower() or path.lower().startswith(top.lower() + "/")


def _unit_roots(con, parents: list[str]) -> set[str]:
    """Folders a person treats as one object: a git repo, a node_modules, the
    '_files' folder of a saved web page. Lowercase paths."""
    roots = {f"{d}/{stem}_files".lower() for d, stem in con.execute(
        "SELECT DISTINCT parent_dir, stem FROM files WHERE ext IN ('htm', 'html')").fetchall()}
    for d in parents:
        low = d.lower() + "/"
        if (i := low.find("/.git/")) > 0:
            roots.add(low[:i])
        if (i := low.find("/node_modules/")) > 0:
            roots.add(low[:i] + "/node_modules")
    roots.discard(norm(str(CONFIG.source_root)).lower().rstrip("/"))
    return roots


_SCORE_CACHE: dict[str, Any] = {}


def _score(con) -> dict[str, Any]:
    """Findability of the proposed tree and of the original; see score.py.

    The files don't change during a session, so what depends only on them is
    worked out once; each score is kept until the rules, the shortcuts or the
    set of inspected files change."""
    from . import score as sc
    cache = _SCORE_CACHE
    ident = con.execute("SELECT count(*), coalesce(sum(size), 0) FROM files").fetchone()
    if cache.get("ident") != ident:
        cache.clear()
        cache["ident"] = ident
        rows = con.execute("SELECT path, parent_dir, name, coalesce(size, 0) FROM files "
                           "ORDER BY path").fetchall()
        cache["scorer"] = sc.Scorer(rows, _unit_roots(con, list({r[1] for r in rows})))
    scorer: sc.Scorer = cache["scorer"]

    al = _aliases(con)
    rules = {}
    for rid, dest, base in con.execute("SELECT rule_id, dest, base FROM rules WHERE active").fetchall():
        try:
            rules[rid] = (_expand(dest, al).strip("/"), base.rstrip("/"))
        except ValueError:
            rules[rid] = ("!UNKNOWN/" + dest.strip("/"), base.rstrip("/"))
    state = con.execute(
        "SELECT f.rule_id, (x.path IS NOT NULL OR m.path IS NOT NULL) FROM files f "
        "LEFT JOIN file_facts x ON x.path = f.path LEFT JOIN file_metadata m ON m.path = f.path "
        "ORDER BY f.path").fetchall()
    owner = [r[0] for r in state]
    seen = [1 if r[1] else 0 for r in state]
    n_seen = sum(seen)
    now_key = (tuple(sorted(rules.items())), n_seen)
    before_key = n_seen
    root = norm(str(CONFIG.source_root)).rstrip("/")

    def rel(p: str) -> str:
        return p[len(root):].strip("/") if p.lower().startswith(root.lower()) else p.strip("/")

    def original(parent: str, rid: Any, path: str) -> str:
        return rel(parent)

    def proposed(parent: str, rid: Any, path: str) -> str:
        r = rules.get(rid)
        if r is None:
            return ("_Unassigned/" + rel(parent)).rstrip("/")
        dest, base = r
        below = parent[len(base) + 1:] if parent.lower().startswith(base.lower() + "/") else ""
        return (dest + "/" + below).rstrip("/")

    if cache.get("now_key") != now_key:
        nob = al.get("nobackup", "_NoBackup").strip("/")
        cache["now"] = scorer.score(owner, seen, proposed, nob)
        cache["now_key"] = now_key
    if cache.get("before_key") != before_key:
        cache["before"] = scorer.score([None] * scorer.n, seen, original, None)
        cache["before_key"] = before_key
    made: set[str] = set()
    for dest, _ in rules.values():
        d = dest.lower()
        while d:
            made.add(d)
            d = d.rpartition("/")[0]
    placed = sum(1 for r in owner if r in rules)
    return {"now": cache["now"], "before": cache["before"], "placed": placed,
            "total": scorer.n, "made": made}


def _estimate(con) -> dict[str, Any]:
    """How findable the proposed tree is, for the agent: a band, what is
    unplaced, and the folders where most of the cost is. The number itself
    stays out of the agent's view; see ui_estimate."""
    from . import score as sc
    r = _score(con)
    return {
        "score": sc.band(r["now"]["score"], r["before"]["score"]),
        "unassigned": r["total"] - r["placed"],
        "weakest": sc.weakest(r["now"], 3, r["made"]),
        "note": PROGRESS_NOTE,
    }


TEXT_PEEK_EXT = {"txt", "csv", "tsv", "json", "xml", "ini", "cfg", "conf", "log", "yaml",
                 "yml", "md", "nfo", "srt", "label", "names"}


def _peek_text(pth: str, n: int = 200) -> str | None:
    """The first characters of a small text file: what extraction finds no
    keywords in (label files, configs) is often obvious at a glance."""
    try:
        with open(pth, "r", encoding="utf-8", errors="replace") as fh:
            t = fh.read(n + 1)
    except OSError:
        return None
    t = t.strip()
    return (t[:n] + "...") if len(t) > n else t or None


# The harness cuts tool results at 24,000 characters, mid-JSON, with no way
# to ask for the rest. Trim the longest list here instead, and say so.
OUTPUT_BUDGET = 20000


def _fit_budget(payload: dict[str, Any]) -> dict[str, Any]:
    def size() -> int:
        return len(json.dumps(payload, indent=2, default=str))

    if size() <= OUTPUT_BUDGET:
        return payload
    cut: dict[str, Any] = {}
    for _ in range(40):
        lists = []
        for k, v in payload.items():
            if isinstance(v, list) and len(v) > 1:
                lists.append((len(json.dumps(v, default=str)), k, None))
            elif isinstance(v, dict):
                for k2, v2 in v.items():
                    if isinstance(v2, list) and len(v2) > 1:
                        lists.append((len(json.dumps(v2, default=str)), k, k2))
        if not lists:
            break
        _, k, k2 = max(lists)
        seq = payload[k] if k2 is None else payload[k][k2]
        name = k if k2 is None else f"{k}.{k2}"
        cut.setdefault(name, len(seq))
        keep = max(1, int(len(seq) * 0.7))
        if k2 is None:
            payload[k] = seq[:keep]
        else:
            payload[k][k2] = seq[:keep]
        if size() <= OUTPUT_BUDGET:
            break
    if cut:
        payload["trimmed"] = {
            name: f"showing {len(payload[name] if '.' not in name else payload[name.split('.')[0]][name.split('.')[1]])} "
                  f"of {n}; narrow with path, match, ext or dates for the rest"
            for name, n in cut.items()}
    return payload


def ok(payload: dict[str, Any]) -> dict[str, Any]:
    bump("calls")
    payload["job"] = _job(db())
    payload["budget"] = budget_block()
    return _fit_budget(payload)


def fail(msg: str, **extra: Any) -> dict[str, Any]:
    bump("calls")
    return {"error": msg, **extra, "job": _job(db()), "budget": budget_block()}


def safe_tool(fn: Any) -> Any:
    """Turn a crash into a readable failure with the job block still attached.

    An exception escaping a tool reaches the model as 'Error executing tool
    assign' and nothing else: no message, no state, nothing to act on. Every
    tool returns its error instead."""
    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            return fn(*args, **kwargs)
        except Exception as e:
            detail = f"{fn.__name__} failed: {type(e).__name__}: {e}"
            try:
                return fail(detail)
            except Exception:
                # The database itself is unusable; say so without pretending
                # we can still report progress.
                return {"error": detail, "job": {"unavailable": "the index could not be read"}}
    return wrapper


def _guard(path: str) -> str | None:
    p = norm(path)
    if not in_scope(p):
        return f"outside FIDX_SOURCE_ROOT: {p}"
    if not Path(p).exists():
        return f"not on disk: {p}"
    return None


def _trim_lists(rows: list[dict[str, Any]], n: int = 6) -> list[dict[str, Any]]:
    for r in rows:
        for k, v in r.items():
            if isinstance(v, list) and len(v) > n:
                r[k] = v[:n] + [f"+{len(v) - n} more"]
    return rows


# ============================================================== patterns

_GLOB_CHARS = "*?[{"
_RX_SPECIAL = set(".^$*+?()[]{}|\\")


def _esc(s: str) -> str:
    return "".join("\\" + c if c in _RX_SPECIAL else c for c in s)


def _glob_rx(p: str) -> str:
    out, i, n = [], 0, len(p)
    while i < n:
        if p.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
            continue
        if p.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        c = p[i]
        if c == "*":
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "{" and (j := p.find("}", i)) > i:
            out.append("(?:" + "|".join(_glob_rx(a) for a in p[i + 1:j].split(",")) + ")")
            i = j
        elif c == "[" and (j := p.find("]", i + 1)) > i:
            body = p[i + 1:j]
            out.append("[" + ("^" + body[1:] if body.startswith("!") else body) + "]")
            i = j
        else:
            out.append(_esc(c))
        i += 1
    return "".join(out)


def _absolute(pattern: str, cwd: str) -> str:
    p = pattern.strip().replace("\\", "/")
    if not (p.startswith("/") or (len(p) > 1 and p[1] == ":")):
        p = cwd.rstrip("/") + "/" + p
    return posixpath.normpath(p)


# spec = literal prefix length * SPEC_SCALE + literal characters after the first
# wildcard. The prefix dominates, so a deeper folder rule still beats a broad
# extension rule; the tail breaks ties within one folder, so '*.pdf' beats '*'
# and 'IMG_*.jpg' beats '*.jpg'. SPEC_VERSION marks databases ranked this way.
SPEC_SCALE = 1000
SPEC_VERSION = "2"


def _tail_literals(tail: str) -> int:
    """Literal characters in the part of a glob after its first wildcard.

    '*.pdf' -> 4, '**/IMG_*' -> 4. Braces count their shortest alternative, a
    character class counts as one, and separators count for nothing."""
    t = re.sub(r"\{([^}]*)\}", lambda m: min(m.group(1).split(","), key=len), tail)
    t = re.sub(r"\[[^\]]*\]", "x", t)
    return len(t.replace("*", "").replace("?", "").replace("/", ""))


def _glob_spec(a: str) -> int:
    """Specificity of an absolute glob or bare path (see SPEC_SCALE)."""
    hits = [a.find(c) for c in _GLOB_CHARS if c in a]
    if not hits:  # A bare file or folder outranks any pattern at its level.
        return (len(a) + 1) * SPEC_SCALE
    first = min(hits)
    return first * SPEC_SCALE + min(_tail_literals(a[first:]), SPEC_SCALE - 1)


def _compiled_spec(main: dict[str, Any]) -> int:
    """Recompute a stored rule's specificity from its compiled form."""
    sig = main["sig"]
    if sig.startswith("cluster:"):  # An explicit file list: as specific as it gets.
        return (len(main["base"]) + 1) * SPEC_SCALE + SPEC_SCALE - 1
    if main["kind"] == "re":
        return len(main["base"]) * SPEC_SCALE
    return _glob_spec(sig)


def _compile(pattern: str, cwd: str, con=None) -> dict[str, Any]:
    """Turn a user pattern into {kind, regex, base, scope, spec, sig}.

    base  -- directory that destination paths are computed relative to
    scope -- directory used to prune the scan (starts_with on path_key)
    spec  -- specificity, see SPEC_SCALE
    """
    pattern = pattern.strip()

    if pattern.startswith("cluster:"):
        clusters = json.loads(_session_get(con, "clusters", "{}") or "{}") if con else {}
        members = clusters.get(pattern.split(":", 1)[1].strip())
        if not members:
            raise ValueError(f"{pattern} is not in the last survey(view='clusters') result.")
        cp = posixpath.commonpath(members)
        base = cp if len(members) > 1 else posixpath.dirname(cp)
        rx = "(?i)^(?:" + "|".join(_esc(m) for m in members) + ")$"
        sig = "cluster:" + hashlib.md5("|".join(sorted(m.lower() for m in members))
                                       .encode()).hexdigest()[:12]
        out = {"kind": "glob", "regex": rx, "base": base, "scope": base, "sig": sig}
        return {**out, "spec": _compiled_spec(out)}

    if pattern.startswith("re:"):
        rx, base = pattern[3:], cwd.rstrip("/")
        return {"kind": "re", "regex": "(?i)" + rx, "base": base, "scope": base,
                "spec": len(base) * SPEC_SCALE, "sig": f"re:{base.lower()}::{rx}"}

    a = _absolute(pattern, cwd)
    hits = [a.find(c) for c in _GLOB_CHARS if c in a]
    if not hits:  # a bare file or folder: matches itself and everything under it
        base = posixpath.dirname(a)
        return {"kind": "glob", "regex": "(?i)^" + _esc(a) + "(?:/.*)?$", "base": base,
                "scope": base, "spec": _glob_spec(a), "sig": a.lower()}
    lit = a[:min(hits)]
    base = lit[:lit.rfind("/")] if "/" in lit else lit
    return {"kind": "glob", "regex": "(?i)^" + _glob_rx(a) + "$", "base": base,
            "scope": base, "spec": _glob_spec(a), "sig": a.lower()}


def _pred(c: dict[str, Any], col: str = "f") -> tuple[str, list[Any]]:
    sql = f"(starts_with({col}.path_key, ?) AND "
    ps: list[Any] = [prefix_key(c["scope"])]
    if c["kind"] == "re":
        sql += f"regexp_matches(substr({col}.path, ?), ?))"
        ps += [len(c["base"]) + 2, c["regex"]]
    else:
        sql += f"regexp_matches({col}.path, ?))"
        ps.append(c["regex"])
    return sql, ps


def _rule_pred(spec: dict[str, Any], col: str = "f") -> tuple[str, list[Any]]:
    sql, ps = _pred(spec["main"], col)
    for e in spec["excl"]:
        s, p = _pred(e, col)
        sql += " AND NOT " + s
        ps += p
    return sql, ps


def _reresolve(con) -> None:
    """Recompute ownership for every path in temp table _r. Weakest rule first,
    so the strongest matching rule is the last write."""
    con.execute("UPDATE files SET rule_id = NULL WHERE path_key IN (SELECT path_key FROM _r)")
    rules = con.execute("SELECT rule_id, compiled FROM rules WHERE active "
                        "ORDER BY priority, spec, rule_id").fetchall()
    for rid, compiled in rules:
        s, p = _rule_pred(json.loads(compiled))
        con.execute(
            "UPDATE files SET rule_id = ? WHERE path_key IN ("
            f" SELECT f.path_key FROM files f WHERE f.path_key IN (SELECT path_key FROM _r) AND {s})",
            [rid] + p)


# ============================================================== survey

@mcp.tool()
@safe_tool
def survey(
    path: str | None = None,
    view: Literal["tree", "gaps", "loose", "files", "families", "bursts", "dupes",
                  "clusters", "rules"] = "tree",
    match: str | None = None,
    ext: list[str] | None = None,
    mtime_from: str | None = None,
    mtime_to: str | None = None,
    unassigned: bool | None = None,
    limit: int = 40,
) -> dict[str, Any]:
    """Look at the archive without reading any file. Free.

    `path` moves you there and sticks: later relative patterns, here and in
    inspect/assign, resolve from it. Views:
      tree      children of path: files, bytes, extensions, date span,
                how many are still unassigned; plus project markers (.git,
                package.json, ...) that make a folder one project
      gaps      folders under path that still hold unassigned files
      loose     files sitting directly in path, not in any subfolder, by
                name, with where each is going. Unassigned only unless
                unassigned=False
      files     individual files, with where each one is going
      families  filename families (DSC_0032, page835) with a ready glob
      bursts    files written in the same hour: usually one download,
                scan batch or export
      dupes     same name + size files, and folders with identical contents
      clusters  unassigned, already-inspected files grouped by meaning;
                assign one with match='cluster:<id>'
      rules     what has been assigned here and where it goes
    Narrow any view with match (glob), ext, mtime_from/mtime_to, unassigned.

    Every view also returns a rough `estimate` of progress on the whole job and
    the destinations that look weakest.
    """
    con = db()
    cwd = _cwd(con)
    if path:
        cwd = _absolute(path, cwd)
        if not con.execute("SELECT count(*) FROM files WHERE starts_with(path_key, ?)",
                           [prefix_key(cwd)]).fetchone()[0]:
            return fail(f"No indexed files under {cwd}.")
        _session_set(con, "cwd", cwd)

    try:
        w, p = ["starts_with(f.path_key, ?)"], [prefix_key(cwd)]
        if match:
            s, ps = _pred(_compile(match, cwd, con))
            w.append(s)
            p += ps
        if ext:
            w.append("f.ext IN (" + ",".join("?" * len(ext)) + ")")
            p += [e.lower().lstrip(".") for e in ext]
        if mtime_from:
            w.append("f.mtime >= CAST(? AS TIMESTAMP)")
            p.append(mtime_from)
        if mtime_to:
            w.append("f.mtime < CAST(? AS TIMESTAMP)")
            p.append(mtime_to)
        if unassigned is not None:
            w.append("f.rule_id IS NULL" if unassigned else "f.rule_id IS NOT NULL")
    except ValueError as e:
        return fail(str(e))
    where, lim = " AND ".join(w), max(1, min(int(limit), 200))
    out: dict[str, Any] = {"at": cwd, "view": view}

    try:
        if view == "tree":
            pk = prefix_key(cwd)
            off = len(pk) + 1
            child = ("CASE WHEN position('/' IN substr(f.path, ?)) = 0 THEN '(loose files: view=loose)' "
                     "ELSE substr(f.path, ?, position('/' IN substr(f.path, ?)) - 1) END")
            out["children"] = rows_to_dicts(con.execute(
                f"SELECT {child} AS child, count(*) files, coalesce(sum(size),0) bytes, "
                "count(*) FILTER (WHERE f.rule_id IS NULL) unassigned, "
                "count(DISTINCT ext) n_exts, CAST(min(mtime) AS VARCHAR) t0, "
                f"CAST(max(mtime) AS VARCHAR) t1 FROM files f WHERE {where} "
                f"GROUP BY child ORDER BY files DESC LIMIT {lim}", [off, off, off] + p))
            out["extensions"] = [f"{e or '(none)'}:{n}" for e, n in con.execute(
                f"SELECT ext, count(*) FROM files f WHERE {where} "
                "GROUP BY ext ORDER BY 2 DESC LIMIT 15", p).fetchall()]
            gitdir = "lower(f.parent_dir) LIKE '%/.git'"
            out["project_markers"] = [
                {"folder": _rel(r[0], cwd), "markers": r[1]} for r in con.execute(
                    f"SELECT CASE WHEN {gitdir} THEN substr(f.parent_dir, 1, length(f.parent_dir) - 5) "
                    "ELSE f.parent_dir END root, "
                    f"list(DISTINCT CASE WHEN {gitdir} THEN '.git' ELSE f.name END) "
                    f"FROM files f WHERE {where} AND (lower(f.name) IN ("
                    "'package.json','requirements.txt','pyproject.toml','cargo.toml','go.mod',"
                    "'gemfile','dockerfile','makefile','setup.py','pom.xml','cmakelists.txt') "
                    f"OR ({gitdir} AND lower(f.name) = 'head')) "
                    "GROUP BY root ORDER BY root LIMIT 40", p).fetchall()]

        elif view == "gaps":
            rows = rows_to_dicts(con.execute(
                "SELECT f.parent_dir folder, count(*) files, coalesce(sum(size),0) bytes, "
                f"list(DISTINCT ext) exts FROM files f WHERE {where} AND f.rule_id IS NULL "
                f"GROUP BY f.parent_dir ORDER BY files DESC LIMIT {lim}", p))
            for r in rows:
                r["folder"] = _rel(r["folder"], cwd)
            out["gaps"] = _trim_lists(rows)

        elif view == "loose":
            # "What is lying around in this folder" is the question that keeps
            # coming up, and it was previously a shell detour: view='files' is
            # recursive, so the loose files were buried in the subtree listing.
            lw, lp = list(w), list(p)
            lw.append("f.parent_key = ?")
            lp.append(key(cwd))
            if unassigned is None:
                lw.append("f.rule_id IS NULL")
            rows = rows_to_dicts(con.execute(
                "SELECT f.name, f.size, CAST(f.mtime AS VARCHAR) mtime, r.dest going_to "
                "FROM files f LEFT JOIN rules r ON r.rule_id = f.rule_id "
                f"WHERE {' AND '.join(lw)} ORDER BY lower(f.name) LIMIT {lim}", lp))
            total, unplaced = con.execute(
                "SELECT count(*), count(*) FILTER (WHERE rule_id IS NULL) FROM files f "
                "WHERE f.parent_key = ?", [key(cwd)]).fetchone()
            out["loose"] = rows
            out["counts"] = {"loose_files_here": total, "unassigned": unplaced,
                             "shown": len(rows)}

        elif view == "files":
            rows = rows_to_dicts(con.execute(
                "SELECT f.path, f.size, CAST(f.mtime AS VARCHAR) mtime, r.dest going_to "
                f"FROM files f LEFT JOIN rules r ON r.rule_id = f.rule_id WHERE {where} "
                f"ORDER BY f.path LIMIT {lim}", p))
            for r in rows:
                r["path"] = _rel(r["path"], cwd)
            out["files"] = rows

        elif view == "families":
            rows = rows_to_dicts(con.execute(
                "SELECT regexp_extract(lower(f.stem), '^([^0-9]*)[0-9]', 1) AS family, "
                "count(*) files, coalesce(sum(size),0) bytes, count(DISTINCT parent_dir) dirs, "
                "list(DISTINCT ext) exts, CAST(min(mtime) AS VARCHAR) t0, "
                f"CAST(max(mtime) AS VARCHAR) t1 FROM files f WHERE {where} "
                "GROUP BY family HAVING family <> '' AND count(*) >= 3 "
                f"ORDER BY files DESC LIMIT {lim}", p))
            for r in rows:
                r["glob"] = f"**/{r['family']}*"
            out["families"] = _trim_lists(rows)

        elif view == "bursts":
            rows = rows_to_dicts(con.execute(
                "SELECT CAST(date_trunc('hour', f.mtime) AS VARCHAR) burst_hour, count(*) files, "
                "count(DISTINCT parent_dir) dirs, list(DISTINCT ext) exts, "
                f"min(parent_dir) a_folder FROM files f WHERE {where} AND f.mtime IS NOT NULL "
                f"GROUP BY 1 HAVING count(*) >= 5 ORDER BY files DESC LIMIT {lim}", p))
            for r in rows:
                r["a_folder"] = _rel(r["a_folder"], cwd)
            out["bursts"] = _trim_lists(rows)

        elif view == "dupes":
            files = rows_to_dicts(con.execute(
                "SELECT lower(f.name) AS name, f.size, count(*) copies, "
                "list(f.parent_dir ORDER BY f.parent_dir) folders "
                f"FROM files f WHERE {where} AND f.size > 0 "
                "GROUP BY lower(f.name), f.size HAVING count(*) > 1 "
                f"ORDER BY f.size * count(*) DESC LIMIT {lim}", p))
            for r in files:
                r["folders"] = [_rel(d, cwd) for d in r["folders"]]
                r["wasted_bytes"] = r["size"] * (r["copies"] - 1)
            folders = rows_to_dicts(con.execute(
                "WITH d AS (SELECT f.parent_dir, count(*) n, coalesce(sum(size),0) b, "
                "md5(string_agg(lower(f.name) || ':' || coalesce(f.size,0), '|' "
                "ORDER BY lower(f.name))) sig "
                f"FROM files f WHERE {where} GROUP BY f.parent_dir HAVING count(*) >= 3) "
                "SELECT n files_each, b bytes_each, count(*) copies, "
                "list(parent_dir ORDER BY parent_dir) folders FROM d "
                f"GROUP BY sig, n, b HAVING count(*) > 1 ORDER BY b * count(*) DESC LIMIT {lim}", p))
            for r in folders:
                r["folders"] = [_rel(d, cwd) for d in r["folders"]]
            out["duplicate_folders"] = _trim_lists(folders)
            out["duplicate_files"] = _trim_lists(files, 4)

        elif view == "clusters":
            rows = rows_to_dicts(con.execute(
                "SELECT f.path, f.name, x.subject, x.keywords, x.doc_type "
                f"FROM files f JOIN file_facts x ON x.path = f.path WHERE {where} "
                "AND f.rule_id IS NULL AND (x.subject IS NOT NULL OR len(x.keywords) > 0) "
                "ORDER BY f.path LIMIT 400", p))
            if len(rows) < 3:
                return fail(f"Only {len(rows)} unassigned inspected files here. "
                            "inspect some first.")
            texts = [" ".join(filter(None, [r["name"], r.get("subject") or "",
                                            " ".join(map(str, r.get("keywords") or []))]))
                     for r in rows]
            try:
                vecs = embed_texts(texts)
            except Exception as e:
                return fail(f"embedding failed: {type(e).__name__}: {e}")
            labels = cosine_clusters(vecs, threshold=0.72)
            groups: dict[int, list[dict[str, Any]]] = {}
            for r, lab in zip(rows, labels):
                groups.setdefault(lab, []).append(r)
            saved, listed = {}, []
            for lab, members in sorted(groups.items(), key=lambda kv: -len(kv[1])):
                if lab == -1:
                    continue
                saved[str(lab)] = [m["path"] for m in members]
                listed.append({
                    "match": f"cluster:{lab}",
                    "files": len(members),
                    "doc_types": dict(Counter(m["doc_type"] or "?" for m in members)),
                    "examples": [f"{_rel(m['path'], cwd)} -- {(m.get('subject') or '')[:100]}"
                                 for m in members[:4]],
                })
            _session_set(con, "clusters", json.dumps(saved))
            out["clusters"] = listed
            out["loners"] = [_rel(m["path"], cwd) for m in groups.get(-1, [])[:40]]

        elif view == "rules":
            rows = rows_to_dicts(con.execute(
                "SELECT r.match, r.excl_src AS exclude, r.dest, r.why, r.priority, "
                "count(f.path_key) files_held FROM rules r "
                "LEFT JOIN files f ON f.rule_id = r.rule_id WHERE r.active AND "
                "(starts_with(lower(r.base), lower(?)) OR starts_with(lower(?), lower(r.base))) "
                "GROUP BY r.rule_id, r.match, r.excl_src, r.dest, r.why, r.priority, r.base, r.spec "
                "ORDER BY r.base, r.spec LIMIT ?", [cwd, cwd, lim]))
            for r in rows:
                r["exclude"] = json.loads(r["exclude"] or "[]")
            out["rules"] = rows

        out["estimate"] = _estimate(con)
    except Exception as e:
        return fail(f"{type(e).__name__}: {e}")

    return ok(out)


# ============================================================== inspect

def _save_extract(con, pth: str, r: dict[str, Any]) -> dict[str, Any]:
    content = r.get("content") or ""
    kws = [str(k) for k in (r.get("keywords") or [])]
    chars = len(content.strip())
    con.execute(
        "INSERT INTO file_facts (path, doc_type, keywords, confidence, method, "
        "ocr_forced, languages, content_chars) VALUES (?,?,?,?,?,?,?,?) "
        "ON CONFLICT (path) DO UPDATE SET keywords=excluded.keywords, "
        "method=excluded.method, ocr_forced=excluded.ocr_forced, "
        "languages=excluded.languages, content_chars=excluded.content_chars, "
        "extracted_at=now()::TIMESTAMP",
        [pth, guess_doc_type(pth).value, kws, "medium" if kws else "low", "xberg_text",
         bool(r.get("ocr_forced")), r.get("languages") or [], chars])
    if r.get("metadata"):
        con.execute("INSERT OR REPLACE INTO file_metadata (path, tags) VALUES (?, ?)",
                    [pth, json.dumps(r["metadata"], default=str)])
    bump("extractions")
    return {"doc_type": guess_doc_type(pth).value, "subject": None,
            "keywords": kws, "chars": chars}


def _describe(con, pth: str, hint: str) -> dict[str, Any] | None:
    ext = Path(pth).suffix.lower().lstrip(".")
    text, kws, mode = "", [], "vision"
    if ext in XBERG_EXT and ext not in VISION_EXT:
        r = run_async(xberg_with_ocr_retry([pth], keywords=True))[pth]
        if not r.get("error"):
            text = (r.get("content") or "").strip()
            kws = [str(k) for k in (r.get("keywords") or [])]
            if len(text) >= 200:
                mode = "text"
    if mode == "text":
        ev = evidence_from_text(pth, text, kws, hint=hint)
    elif ext in VISION_EXT:
        ev = evidence_from_image(pth, hint=hint)
    else:
        return None
    con.execute(
        "INSERT INTO file_facts (path, doc_type, subject, keywords, entities, "
        "dates_mentioned, adjacency_signals, anomalies, confidence, method, content_chars) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT (path) DO UPDATE SET "
        "doc_type=excluded.doc_type, subject=excluded.subject, keywords=excluded.keywords, "
        "entities=excluded.entities, dates_mentioned=excluded.dates_mentioned, "
        "adjacency_signals=excluded.adjacency_signals, anomalies=excluded.anomalies, "
        "confidence=excluded.confidence, method=excluded.method, "
        "content_chars=excluded.content_chars, extracted_at=now()::TIMESTAMP",
        [pth, ev.doc_type.value, ev.subject, ev.keywords or kws, ev.entities,
         ev.dates_mentioned, ev.adjacency_signals, ev.anomalies, ev.confidence,
         "xberg_llm" if mode == "text" else "vision", len(text)])
    bump("extractions")
    return {"doc_type": ev.doc_type.value, "subject": ev.subject,
            "keywords": [str(k) for k in (ev.keywords or kws)], "chars": len(text),
            "anomalies": ev.anomalies or [], "via": mode}


@mcp.tool()
@safe_tool
def inspect(
    target: str,
    sample: int = 10,
    describe: Literal["auto", "always", "never"] = "auto",
    max_model_calls: int = 3,
    hint: str = "",
) -> dict[str, Any]:
    """Look inside files. Give a file, a folder or a glob; you get a sample
    spread across its subfolders and dates, never the whole population.

    Text and keywords are extracted for every sampled document (cheap,
    cached). Every sampled image is described by its own caption or keywords
    when it has them, otherwise by the local model (cached). Photos, audio
    and video get their embedded tags. For documents the model runs only
    where extraction wasn't enough -- text with no keywords -- at most
    max_model_calls times; describe='always' forces it, 'never' skips it.
    `hint` passes facts the model can't see ("siblings are Sony service
    manuals"), not conclusions.

    The summary says whether the sample agrees with itself. If it doesn't,
    you're probably looking at a container: survey it and go a level down.
    """
    con = db()
    cwd = _cwd(con)
    try:
        s, p = _pred(_compile(target, cwd, con))
    except ValueError as e:
        return fail(str(e))
    pop = con.execute(f"SELECT f.path, f.ext FROM files f WHERE {s} "
                      "ORDER BY f.parent_dir, f.mtime, f.name LIMIT 50000", p).fetchall()
    if not pop:
        return fail(f"'{target}' matches no indexed files from {cwd}.")

    k = max(1, min(int(sample), CONFIG.max_batch, len(pop)))
    idx = sorted({round(i * (len(pop) - 1) / max(k - 1, 1)) for i in range(k)})
    pick = [(pop[i][0], (pop[i][1] or "").lower()) for i in idx]
    paths = [x[0] for x in pick]

    facts: dict[str, dict[str, Any]] = {}
    ph = ",".join("?" * len(paths))
    for r in rows_to_dicts(con.execute(
            "SELECT path, doc_type, subject, keywords, content_chars chars, method "
            f"FROM file_facts WHERE path IN ({ph})", paths)):
        r["keywords"] = [str(k) for k in (r["keywords"] or [])]
        # Images are only ever described by the model; facts OCR'd from one
        # by an earlier version are dropped and the image described again.
        if Path(r["path"]).suffix.lower().lstrip(".") in VISION_EXT and \
                r.get("method") not in ("vision", "metadata"):
            continue
        facts[r["path"]] = r

    notes: list[str] = []
    errors: dict[str, str] = {}
    todo = [pth for pth, e in pick if e in XBERG_EXT and e not in VISION_EXT and pth not in facts]
    for pth in list(todo):
        g = _guard(pth)
        if g:
            errors[_rel(pth, cwd)] = g
            todo.remove(pth)
    # Size is the one predictor of a hang available before opening the file.
    limit_bytes = CONFIG.max_extract_mb * 1024 * 1024
    oversized = []
    for pth in list(todo):
        try:
            if Path(pth).stat().st_size > limit_bytes:
                oversized.append(_rel(pth, cwd))
                todo.remove(pth)
        except OSError:
            pass
    if oversized:
        notes.append(f"{len(oversized)} file(s) over {CONFIG.max_extract_mb} MB not extracted "
                     f"(name, size and dates still apply): {', '.join(oversized[:5])}")
    if todo:
        try:
            res, timeouts = run_async(xberg_chunked(todo, keywords=True))
            notes.extend(timeouts)
            for pth, r in res.items():
                if r.get("error"):
                    errors[_rel(pth, cwd)] = r["error"]
                else:
                    facts[pth] = _save_extract(con, pth, r)
        except XbergUnavailable as e:
            notes.append(f"text extraction unavailable: {e}")
        except Exception as e:
            notes.append(f"text extraction failed: {type(e).__name__}: {e}")

    media: dict[str, dict[str, Any]] = {}
    image_tags: dict[str, dict[str, Any]] = {}
    for pth, e in pick:
        if e in XBERG_EXT and e not in IMAGE_EXT:
            continue
        row = con.execute("SELECT tags FROM file_metadata WHERE path = ?", [pth]).fetchone()
        tags = json.loads(row[0]) if row else None
        if tags is not None and e in VISION_EXT and "_described" not in tags:
            tags = None     # read before captions and keywords were asked for
        if tags is None and not _guard(pth):
            try:
                if e in VISION_EXT:
                    tags = EXIFTOOL.tags(pth, EXIF_TAGS + IMAGE_TEXT_TAGS)
                    tags["_described"] = 1
                else:
                    tags = EXIFTOOL.tags(pth)
                con.execute("INSERT OR REPLACE INTO file_metadata (path, tags) VALUES (?, ?)",
                            [pth, json.dumps(tags, default=str)])
            except Exception:
                tags = None
        if tags:
            flat = {kk.split(":")[-1]: v for kk, v in tags.items()}
            media[pth] = {t: flat[t] for t in MEDIA_TAGS if t in flat}
            if e in VISION_EXT:
                image_tags[pth] = tags

    # An image whose own metadata says what it shows (a caption, a title,
    # keywords) is taken at its word. Every other image is shown to the model,
    # whatever describe says: OCR of a photo mostly returns noise, and the
    # picture is the evidence.
    captioned = 0
    for pth, e in pick:
        if e not in VISION_EXT or pth in facts or pth not in image_tags:
            continue
        said = described_by_metadata(image_tags[pth])
        if not said:
            continue
        subject, kws = said
        dt = guess_doc_type(pth).value
        con.execute(
            "INSERT INTO file_facts (path, doc_type, subject, keywords, confidence, method, "
            "content_chars) VALUES (?,?,?,?,?,?,?) ON CONFLICT (path) DO UPDATE SET "
            "doc_type=excluded.doc_type, subject=excluded.subject, keywords=excluded.keywords, "
            "confidence=excluded.confidence, method=excluded.method, content_chars=0, "
            "extracted_at=now()::TIMESTAMP",
            [pth, dt, subject[:CONFIG.max_subject_chars], kws, "medium", "metadata", 0])
        facts[pth] = {"doc_type": dt, "subject": subject, "keywords": kws, "chars": 0,
                      "via": "metadata"}
        captioned += 1
    if captioned:
        notes.append(f"{captioned} image(s) described by their own caption or keywords.")

    seen_images = 0
    for pth, e in pick:
        if e not in VISION_EXT or pth in facts or _guard(pth):
            continue
        try:
            d = _describe(con, pth, hint)
            seen_images += 1
            if d:
                facts[pth] = d
        except Exception as ex:
            errors[_rel(pth, cwd)] = f"model: {type(ex).__name__}: {ex}"
    if seen_images:
        notes.append(f"{seen_images} image(s) described by the model.")

    if describe != "never":
        calls = 0
        for pth, e in pick:
            if calls >= max_model_calls:
                break
            if e in VISION_EXT:
                continue
            f = facts.get(pth)
            if f and f.get("subject"):
                continue
            no_text = not f or (f.get("chars") or 0) < 200
            want = (describe == "always" or (no_text and e in IMAGE_EXT)
                    or (f is not None and not no_text and not f["keywords"]))
            if not want or _guard(pth):
                continue
            try:
                d = _describe(con, pth, hint)
                calls += 1
                if d:
                    facts[pth] = d
            except Exception as ex:
                errors[_rel(pth, cwd)] = f"model: {type(ex).__name__}: {ex}"
        if calls:
            notes.append(f"{calls} model call(s) made.")

    rows, kw, types = [], Counter(), Counter()
    for pth, e in pick:
        row: dict[str, Any] = {"file": _rel(pth, cwd)}
        f = facts.get(pth)
        if f:
            types[f.get("doc_type") or "?"] += 1
            clean = [k for k in f["keywords"] if "�" not in k]
            f = {**f, "keywords": clean}
            facts[pth] = f
            kw.update(k.lower() for k in clean[:10])
            row.update({"type": f.get("doc_type"), "keywords": clean[:6]})
            if (f.get("chars") or 0) <= 400 and e in TEXT_PEEK_EXT and not _guard(pth):
                head = _peek_text(pth)
                if head:
                    row["text"] = head
            if f.get("subject"):
                row["subject"] = f["subject"][:140]
            if f.get("anomalies"):
                row["anomalies"] = f["anomalies"][:3]
        if pth in media:
            row["tags"] = media[pth]
        rows.append(row)

    top = [k for k, _ in kw.most_common(15)]
    with_kw = [facts[p_] for p_ in paths if p_ in facts and facts[p_]["keywords"]]
    summary: dict[str, Any] = {
        "population": len(pop), "sampled": len(pick),
        "doc_types": dict(types), "common_keywords": top,
    }
    if with_kw:
        top5 = set(top[:5])
        share = sum(1 for f in with_kw if top5 & {k.lower() for k in f["keywords"]}) / len(with_kw)
        summary["agreement"] = round(share, 2)
        summary["reading"] = ("consistent: likely one unit" if share >= 0.8 else
                              "mixed: likely a container" if share < 0.5 else
                              "partly consistent")
    if media:
        models = Counter(str(m.get("Model")) for m in media.values() if m.get("Model"))
        dates = sorted(str(m.get("DateTimeOriginal") or m.get("CreateDate"))
                       for m in media.values() if m.get("DateTimeOriginal") or m.get("CreateDate"))
        summary["media"] = {"devices": dict(models),
                            "dates": [dates[0], dates[-1]] if dates else None}

    out: dict[str, Any] = {"summary": summary, "sample": rows}
    if errors:
        out["errors"] = errors
    if notes:
        out["notes"] = notes
    return ok(out)


# ============================================================== assign

@mcp.tool()
@safe_tool
def assign(
    match: str | None,
    to: str,
    exclude: list[str] | None = None,
    why: str = "",
    priority: int = 0,
    preview: bool = False,
) -> dict[str, Any]:
    """Decide where files go. This is the only way anything gets placed.

    match  a glob relative to where you are ('Old Drive/**', '**/*.iso',
           'scans/IMG_{01,02}*'), 're:<regex>', or 'cluster:<id>' from survey.
           A bare folder name moves the folder in by name; 'folder/**' pours
           its contents in.
    to     a shortcut ('@tax', '@tax/2014', '@proj/rover') or a plain path.
           '@w2=@tax/W-2' defines a new shortcut and uses it (match may be
           empty to only define it). '-' deletes the rule with exactly this match.
    exclude  globs this rule does not claim. They fall through to other rules
           or stay unassigned.

    Overlaps resolve themselves: the deeper folder wins, then within one folder
    the more literal pattern ('*.pdf' beats '*', 'IMG_*.jpg' beats '*.jpg'),
    then the newer rule. Order doesn't matter: '*.pdf' then '*' leaves the
    PDFs where they are. So assign a whole tree, then its exceptions. priority>0
    lets a cross-cutting rule ('**/*.iso' -> @installers) beat folder rules.

    why: one line naming the evidence. preview=True shows the effect only.
    """
    con = db()
    cwd = _cwd(con)
    al = _aliases(con)
    to = (to or "").strip()

    if "=" in to:
        name, target = (x.strip() for x in to.split("=", 1))
        if not name.startswith("@") or "/" in name or len(name) < 2:
            return fail("Define a shortcut as '@name=<destination>'.")
        try:
            _expand(target, al)
        except ValueError as e:
            return fail(str(e))
        al[name[1:]] = target.strip("/")
        if not preview:
            con.execute("INSERT OR REPLACE INTO aliases VALUES (?, ?)", [name[1:], target.strip("/")])
        to = name
        if not match:
            return ok({"shortcut": name, "means": _expand(to, al)})
    if not match:
        return fail("match is required.")

    if to == "-":
        return _remove(con, match, cwd, preview)

    try:
        dest = _expand(to, al)
        main = _compile(match, cwd, con)
        excl = [_compile(e, cwd, con) for e in exclude or []]
    except ValueError as e:
        return fail(str(e))
    spec = {"main": main, "excl": excl}
    where, p = _rule_pred(spec)

    old = [r[0] for r in con.execute(
        "SELECT rule_id FROM rules WHERE active AND signature = ?", [main["sig"]]).fetchall()]
    oldlist = ",".join(str(int(x)) for x in old)
    con.execute(
        "CREATE OR REPLACE TEMP TABLE _m AS SELECT f.path_key, f.path, f.parent_dir, f.ext, "
        "f.size, f.mtime, f.rule_id cur, r.priority cpri, r.spec cspec, r.dest cdest, "
        "r.match cmatch FROM files f LEFT JOIN rules r ON r.rule_id = f.rule_id "
        f"WHERE {where}", p)
    pri, sp = int(priority), int(main["spec"])
    win = (f"(cur IS NULL {'OR cur IN (' + oldlist + ')' if old else ''} OR cpri < {pri} "
           f"OR (cpri = {pri} AND cspec <= {sp}))")
    not_old = f"AND cur NOT IN ({oldlist})" if old else ""

    m_n, m_b = con.execute("SELECT count(*), coalesce(sum(size),0) FROM _m").fetchone()
    if not m_n:
        return fail(f"'{match}' matches no files from {cwd}. "
                    "Try survey(view='files', match=...) to check the pattern.")
    w_n, w_b = con.execute(
        f"SELECT count(*), coalesce(sum(size),0) FROM _m WHERE {win}").fetchone()
    taken = dict(con.execute(
        f"SELECT cdest, count(*) FROM _m WHERE {win} AND cur IS NOT NULL {not_old} "
        "GROUP BY cdest ORDER BY 2 DESC").fetchall())
    held = [f"{n} by '{mt}' -> {d}" for d, mt, n in con.execute(
        f"SELECT cdest, cmatch, count(*) FROM _m WHERE NOT {win} "
        "GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 5").fetchall()]
    exts = [f"{e or '(none)'}:{n}" for e, n in con.execute(
        f"SELECT ext, count(*) FROM _m WHERE {win} GROUP BY ext ORDER BY 2 DESC LIMIT 8").fetchall()]
    t0, t1, dirs = con.execute(
        f"SELECT CAST(min(mtime) AS VARCHAR), CAST(max(mtime) AS VARCHAR), "
        f"count(DISTINCT parent_dir) FROM _m WHERE {win}").fetchone()
    # Destination base: the folder relative paths are computed from. For a glob
    # it is the pattern's own literal prefix. A regex has none, so its base used
    # to be the working directory and every destination kept the whole relative
    # path -- 'Personal/keys.txt' landing in '<dest>/Personal/keys.txt'. Using
    # the common parent of what actually matched removes that extra nesting
    # while still preserving structure when the matches span folders. It is
    # stored separately from the match base, which the regex is anchored to.
    dest_base = main["base"].rstrip("/")
    if main["kind"] == "re" and w_n:
        parents = [r[0] for r in con.execute(
            f"SELECT DISTINCT parent_dir FROM _m WHERE {win}").fetchall()]
        if parents:
            dest_base = norm(posixpath.commonpath(parents)).rstrip("/")
    listed = con.execute(
        f"SELECT path FROM _m WHERE {win} ORDER BY parent_dir, path "
        f"LIMIT {CONFIG.max_match_list + 1}").fetchall()
    full_list = 0 < w_n <= CONFIG.max_match_list
    examples = [f"{_rel(r[0], cwd)} -> {dest}/{r[0][len(dest_base) + 1:]}"
                for r in (listed if full_list else listed[:3])]

    warnings: list[str] = []
    if w_n == 0:
        warnings.append("Every match is held by a more specific rule; this changes nothing.")
    if len(exts) > 6 and dirs and dirs < 3:
        warnings.append("Many file types in one or two folders: may be a container, not a unit.")
    if not why.strip():
        warnings.append("No why given. It is the only record of this decision.")

    # A rule that places nothing is dead weight: it is recorded, it shows up in
    # survey(view='rules'), and it places no files however the rest of the rule
    # set changes. Refusing it turns a silent no-op into one readable answer.
    if w_n == 0 and not preview:
        preview = True
        warnings.append(
            "Not recorded, because it would place no files. Raise priority above the "
            "rules listed in kept_by_stronger_rules, or narrow the pattern so it is "
            "more specific than they are, then assign again.")

    # A sweep resolved from an unexpected place is the costly mistake: '**'
    # meant for three files once matched 380,579 and took the 188 no other
    # rule held. So a pattern that starts with a wildcard and matches a large
    # share of the archive is shown first, and recorded only when the same
    # assign is repeated.
    total = con.execute("SELECT count(*) FROM files").fetchone()[0] or 1
    confirm = f"{main['sig']}|{to}|{exclude or []}"
    sweep = match.lstrip("./").startswith(("*", "{", "[", "?"))
    if sweep and m_n > max(2000, 0.05 * total) and not preview             and _session_get(con, "confirm") != confirm:
        preview = True
        warnings.insert(0, (
            f"Not recorded yet: '{match}' from {cwd} matches {m_n:,} files "
            f"({100 * m_n / total:.0f}% of the archive) and would place {w_n:,}. If that is "
            "right, make the same assign again and it will be recorded."))
        _session_set(con, "confirm", confirm)
    elif not preview:
        _session_set(con, "confirm", "")

    if not preview:
        # One transaction, new rule first, old rule retired last. Replacing a
        # rule used to be three autocommitted statements starting with the
        # delete, so a failure anywhere after it left the old rule gone and no
        # new rule in its place -- the files silently fell back to whatever
        # catch-all was underneath. Now a failure changes nothing at all.
        try:
            con.execute("BEGIN TRANSACTION")
            rid = _next_rule_id(con)
            con.execute(
                "INSERT INTO rules (rule_id, match, signature, compiled, base, excl_src, dest, why, "
                "priority, spec) VALUES (?,?,?,?,?,?,?,?,?,?)",
                [rid, match, main["sig"], json.dumps(spec), dest_base,
                 json.dumps(exclude or []), to, why, pri, sp])
            con.execute(f"UPDATE files SET rule_id = ? WHERE path_key IN "
                        f"(SELECT path_key FROM _m WHERE {win})", [rid])
            if old:
                con.execute(f"UPDATE rules SET active = FALSE WHERE rule_id IN ({oldlist})")
                con.execute("CREATE OR REPLACE TEMP TABLE _r AS SELECT path_key FROM files "
                            f"WHERE rule_id IN ({oldlist})")
                _reresolve(con)
            con.execute("COMMIT")
        except Exception as e:
            try:
                con.execute("ROLLBACK")
            except Exception:
                pass
            return fail(f"Rule NOT recorded and nothing was changed -- "
                        f"{type(e).__name__}: {e}", match=match, to=dest)

    out: dict[str, Any] = {
        "preview" if preview else "committed": True,
        "from": dest_base or cwd,
        "to": dest,
        "matched": {"files": m_n, "bytes": m_b},
        "placed": {"files": w_n, "bytes": w_b},
        "shape": {"extensions": exts, "dates": [t0, t1], "folders": dirs},
        ("every_match" if full_list else "examples"): examples,
    }
    if w_n > CONFIG.max_match_list:
        out["examples_note"] = (f"{w_n} files placed; 3 shown. survey(view='files', "
                                f"match='{match}') lists them.")
    if old:
        out["replaced_earlier_rule"] = True
    if taken:
        out["taken_from"] = taken
    if held:
        out["kept_by_stronger_rules"] = held
    if warnings:
        out["warnings"] = warnings
    out["estimate"] = _estimate(con)
    return ok(out)


def _remove(con, match: str, cwd: str, preview: bool) -> dict[str, Any]:
    try:
        sig = _compile(match, cwd, con)["sig"]
    except ValueError as e:
        return fail(str(e))
    old = [r[0] for r in con.execute(
        "SELECT rule_id FROM rules WHERE active AND signature = ?", [sig]).fetchall()]
    if not old:
        near = [f"{m} -> {d}" for m, d in con.execute(
            "SELECT match, dest FROM rules WHERE active AND starts_with(lower(base), lower(?)) "
            "ORDER BY spec LIMIT 10", [cwd]).fetchall()]
        return fail(f"No rule with match '{match}' from here.", rules_here=near)
    oldlist = ",".join(str(int(x)) for x in old)
    n = con.execute(f"SELECT count(*) FROM files WHERE rule_id IN ({oldlist})").fetchone()[0]
    # Say exactly which rule went: the same pattern can exist at several scopes.
    gone = [{"match": m, "from": b, "to": d, "why": w} for m, b, d, w in con.execute(
        f"SELECT match, base, dest, why FROM rules WHERE rule_id IN ({oldlist})").fetchall()]
    out: dict[str, Any] = {"removed": match, "rules": gone, "files_released": n}
    if not preview:
        try:
            con.execute("BEGIN TRANSACTION")
            con.execute(f"UPDATE rules SET active = FALSE WHERE rule_id IN ({oldlist})")
            con.execute("CREATE OR REPLACE TEMP TABLE _r AS SELECT path_key FROM files "
                        f"WHERE rule_id IN ({oldlist})")
            _reresolve(con)
            con.execute("COMMIT")
        except Exception as e:
            try:
                con.execute("ROLLBACK")
            except Exception:
                pass
            return fail(f"Rule NOT removed and nothing was changed -- "
                        f"{type(e).__name__}: {e}", match=match)
        out["now_unassigned"] = con.execute(
            "SELECT count(*) FROM files WHERE rule_id IS NULL AND "
            "path_key IN (SELECT path_key FROM _r)").fetchone()[0]
        out["fell_through_to"] = dict(con.execute(
            "SELECT r.dest, count(*) FROM files f JOIN rules r ON r.rule_id = f.rule_id "
            "WHERE f.path_key IN (SELECT path_key FROM _r) GROUP BY 1").fetchall())
    else:
        out["preview"] = True
    return ok(out)


# ============================================================== CLI: ingest / export

def _ts(v: str | None):
    if not v or not v.strip():
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y/%m/%d %H:%M:%S",
                "%m/%d/%Y %I:%M:%S %p", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(v.strip()[:22].strip(), fmt)
        except ValueError:
            continue
    return None


def _ingest(files_csv: str, replace: bool = False) -> None:
    con = db(autobuild=False)
    n = _load_inventory(con, files_csv, replace)
    print(json.dumps({"ingested": n, **_job(con), "estimate": _estimate(con)}, indent=2, default=str))


def _load_inventory(con, files_csv: str, replace: bool = False) -> int:
    """Load an inventory CSV (es.exe's export columns: Filename, Size, Date
    Modified, Date Created).

    Rows are normalised here, written to a scratch CSV, and loaded in one
    statement. Row-at-a-time executemany took minutes for 30k files."""
    src = Path(norm(files_csv))
    if replace:
        con.execute("DELETE FROM files")
    cols = ("path", "path_key", "parent_dir", "parent_key", "name", "stem", "ext", "size",
            "mtime", "ctime", "depth")
    fd, tmp = tempfile.mkstemp(suffix=".csv", prefix="fidx-")
    n = 0
    try:
        with src.open("r", encoding="utf-8-sig", newline="", errors="replace") as fh,                 os.fdopen(fd, "w", encoding="utf-8", newline="") as out:
            reader = csv.DictReader(fh)
            writer = csv.writer(out)
            writer.writerow(cols)
            headers = {snake(h): h for h in (reader.fieldnames or [])}
            pcol = headers.get(snake("Filename")) or (reader.fieldnames or [None])[0]
            scol = headers.get(snake("Size"))
            mcol = headers.get(snake("Date Modified"))
            ccol = headers.get(snake("Date Created"))
            for row in reader:
                raw = (row.get(pcol) or "").strip()
                if not raw:
                    continue
                f = split_path(raw)
                try:
                    size = int(float(row.get(scol) or 0)) if scol else None
                except (TypeError, ValueError):
                    size = None
                mt = _ts(row.get(mcol) if mcol else None)
                ct = _ts(row.get(ccol) if ccol else None)
                writer.writerow((f["path"], f["path_key"], f["parent_dir"], f["parent_key"],
                                 f["name"], f["stem"], f["ext"] or "",
                                 "" if size is None else size,
                                 mt.isoformat(sep=" ") if mt else "",
                                 ct.isoformat(sep=" ") if ct else "", f["depth"]))
                n += 1
        types = {"path": "VARCHAR", "path_key": "VARCHAR", "parent_dir": "VARCHAR",
                 "parent_key": "VARCHAR", "name": "VARCHAR", "stem": "VARCHAR",
                 "ext": "VARCHAR", "size": "BIGINT", "mtime": "TIMESTAMP",
                 "ctime": "TIMESTAMP", "depth": "INTEGER"}
        spec = "{" + ", ".join(f"'{c}': '{t}'" for c, t in types.items()) + "}"
        con.execute(
            f"INSERT OR REPLACE INTO files ({', '.join(cols)}) "
            f"SELECT {', '.join(cols)} FROM read_csv(?, header=true, columns={spec}, "
            "quote='\"', escape='\"', nullstr='', all_varchar=false)", [norm(tmp)])
        con.execute("UPDATE files SET ext = NULL WHERE ext = ''")
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    # rules outlive the inventory: re-apply them to whatever was loaded
    con.execute("CREATE OR REPLACE TEMP TABLE _r AS SELECT path_key FROM files")
    _reresolve(con)
    return n


def _export(out_path: str) -> None:
    con = db(autobuild=False)
    _write_plan(con, out_path)
    print(json.dumps({"written": norm(out_path), **_job(con),
                      "estimate": _estimate(con)}, indent=2, default=str))


def _write_plan(con, out_path: str) -> None:
    al = _aliases(con)
    con.execute("CREATE OR REPLACE TEMP TABLE _d (rule_id INTEGER, dest TEXT, base TEXT, rule TEXT)")
    rows = []
    for rid, dest, base, match in con.execute(
            "SELECT rule_id, dest, base, match FROM rules WHERE active").fetchall():
        try:
            exp = _expand(dest, al)
        except ValueError:
            exp = "!UNKNOWN/" + dest
        rows.append((rid, exp, base.rstrip("/"), match))
    if rows:
        con.executemany("INSERT INTO _d VALUES (?,?,?,?)", rows)
    sql = ("SELECT f.path, f.size, d.dest || '/' || substr(f.path, length(d.base) + 2) AS new_path, "
           "d.rule FROM files f LEFT JOIN _d d ON d.rule_id = f.rule_id "
           "ORDER BY new_path NULLS FIRST, f.path")
    dest = norm(out_path).replace("'", "''")
    con.execute(f"COPY ({sql}) TO '{dest}' WITH (HEADER, DELIMITER ',')")


def main() -> None:
    args = sys.argv[1:]
    if args[:1] == ["ingest"] and len(args) > 1:
        _ingest(args[1], replace="--replace" in args)
        return
    if args[:1] == ["export"] and len(args) > 1:
        _export(args[1])
        return
    if os.environ.get("FIDX_UI") == "1":
        from . import ui  # noqa: F401  registers the GUI's tools
    try:
        mcp.run()
    finally:
        EXIFTOOL.close()


if __name__ == "__main__":
    main()
