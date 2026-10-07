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

Every response carries a `job` block (coverage, biggest gaps, shortcuts), so
nothing depends on the model remembering state.

The first tool call on a tree with no index builds one with es.exe (Everything)
and keeps the inventory CSV next to the db. Re-ingest and export are
command-line steps, not tools:
    python -m <package>.server ingest inventory.csv [--replace]
    python -m <package>.server export plan.csv
"""

from __future__ import annotations

import csv
import hashlib
import json
import posixpath
import re
import subprocess
import sys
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
    XBERG_EXT,
    XbergUnavailable,
    cosine_clusters,
    embed_texts,
    evidence_from_image,
    evidence_from_text,
    guess_doc_type,
    run_async,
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
    "sys": "_NoBackup/System",
    "unsorted": "_Unsorted",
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
    total, assigned, ubytes = con.execute(
        "SELECT count(*), count(rule_id), "
        "coalesce(sum(size) FILTER (WHERE rule_id IS NULL), 0) FROM files").fetchone()
    cwd = _cwd(con)
    here = con.execute(
        "SELECT count(*) FROM files WHERE rule_id IS NULL AND starts_with(path_key, ?)",
        [prefix_key(cwd)]).fetchone()[0]
    gaps = con.execute(
        "SELECT parent_dir, count(*) FROM files WHERE rule_id IS NULL "
        "GROUP BY parent_dir ORDER BY 2 DESC LIMIT 5").fetchall()
    nrules = con.execute("SELECT count(*) FROM rules WHERE active").fetchone()[0]
    job = {
        "unassigned": total - assigned,
        "unassigned_bytes": ubytes,
        "coverage_pct": round(100.0 * assigned / total, 1) if total else 0.0,
        "you_are_at": cwd,
        "unassigned_here": here,
        "biggest_gaps": [f"{d} ({n})" for d, n in gaps],
        "rules": nrules,
        "shortcuts": " ".join("@" + k for k in sorted(_aliases(con))),
    }
    if _BUILD_ERROR:
        job["index_build_error"] = _BUILD_ERROR
    if _RERANK_NOTE:
        job["notice"] = _RERANK_NOTE
    if total and total == assigned:
        job["next"] = ("Every file is placed. Check survey(view='dupes') and what went "
                       "to @unsorted, then stop.")
    return job


def ok(payload: dict[str, Any]) -> dict[str, Any]:
    bump("calls")
    payload["job"] = _job(db())
    payload["budget"] = budget_block()
    return payload


def fail(msg: str, **extra: Any) -> dict[str, Any]:
    bump("calls")
    return {"error": msg, **extra, "job": _job(db()), "budget": budget_block()}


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
def survey(
    path: str | None = None,
    view: Literal["tree", "gaps", "files", "families", "bursts", "dupes",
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
      files     individual files, with where each one is going
      families  filename families (DSC_0032, page835) with a ready glob
      bursts    files written in the same hour: usually one download,
                scan batch or export
      dupes     same name + size files, and folders with identical contents
      clusters  unassigned, already-inspected files grouped by meaning;
                assign one with match='cluster:<id>'
      rules     what has been assigned here and where it goes
    Narrow any view with match (glob), ext, mtime_from/mtime_to, unassigned.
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
            child = ("CASE WHEN position('/' IN substr(f.path, ?)) = 0 THEN '(files here)' "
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
    if ext in XBERG_EXT:
        r = run_async(xberg_with_ocr_retry([pth], keywords=True))[pth]
        if not r.get("error"):
            text = (r.get("content") or "").strip()
            kws = [str(k) for k in (r.get("keywords") or [])]
            if len(text) >= 200:
                mode = "text"
    if mode == "text":
        ev = evidence_from_text(pth, text, kws, hint=hint)
    elif ext in IMAGE_EXT:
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
def inspect(
    target: str,
    sample: int = 10,
    describe: Literal["auto", "always", "never"] = "auto",
    max_model_calls: int = 3,
    hint: str = "",
) -> dict[str, Any]:
    """Look inside files. Give a file, a folder or a glob; you get a sample
    spread across its subfolders and dates, never the whole population.

    Text and keywords are extracted for every sampled file (cheap, cached).
    Photos, audio and video get their embedded tags. The local model runs only
    where that wasn't enough -- images with no text, or text with no
    keywords -- at most max_model_calls times. describe='always' forces it,
    'never' skips it. `hint` passes facts the model can't see ("siblings are
    Sony service manuals"), not conclusions.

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
            "SELECT path, doc_type, subject, keywords, content_chars chars "
            f"FROM file_facts WHERE path IN ({ph})", paths)):
        r["keywords"] = [str(k) for k in (r["keywords"] or [])]
        facts[r["path"]] = r

    notes: list[str] = []
    errors: dict[str, str] = {}
    todo = [pth for pth, e in pick if e in XBERG_EXT and pth not in facts]
    for pth in list(todo):
        g = _guard(pth)
        if g:
            errors[_rel(pth, cwd)] = g
            todo.remove(pth)
    if todo:
        try:
            res = run_async(xberg_with_ocr_retry(todo, keywords=True))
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
    for pth, e in pick:
        if e in XBERG_EXT and e not in IMAGE_EXT:
            continue
        row = con.execute("SELECT tags FROM file_metadata WHERE path = ?", [pth]).fetchone()
        tags = json.loads(row[0]) if row else None
        if tags is None and not _guard(pth):
            try:
                tags = EXIFTOOL.tags(pth)
                con.execute("INSERT OR REPLACE INTO file_metadata (path, tags) VALUES (?, ?)",
                            [pth, json.dumps(tags, default=str)])
            except Exception:
                tags = None
        if tags:
            flat = {kk.split(":")[-1]: v for kk, v in tags.items()}
            media[pth] = {t: flat[t] for t in MEDIA_TAGS if t in flat}

    if describe != "never":
        calls = 0
        for pth, e in pick:
            if calls >= max_model_calls:
                break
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
            kw.update(k.lower() for k in f["keywords"][:10])
            row.update({"type": f.get("doc_type"), "keywords": f["keywords"][:6]})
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
    base = main["base"].rstrip("/")
    examples = [f"{_rel(r[0], cwd)} -> {dest}/{r[0][len(base) + 1:]}" for r in con.execute(
        f"SELECT path FROM _m WHERE {win} ORDER BY parent_dir, path LIMIT 3").fetchall()]

    warnings: list[str] = []
    if w_n == 0:
        warnings.append("Every match is held by a more specific rule; this changes nothing.")
    if len(exts) > 6 and dirs and dirs < 3:
        warnings.append("Many file types in one or two folders: may be a container, not a unit.")
    if not why.strip():
        warnings.append("No why given. It is the only record of this decision.")

    if not preview:
        if old:
            con.execute(f"UPDATE rules SET active = FALSE WHERE rule_id IN ({oldlist})")
        rid = con.execute("SELECT nextval('rule_seq')").fetchone()[0]
        con.execute(
            "INSERT INTO rules (rule_id, match, signature, compiled, base, excl_src, dest, why, "
            "priority, spec) VALUES (?,?,?,?,?,?,?,?,?,?)",
            [rid, match, main["sig"], json.dumps(spec), main["base"],
             json.dumps(exclude or []), to, why, pri, sp])
        con.execute(f"UPDATE files SET rule_id = ? WHERE path_key IN "
                    f"(SELECT path_key FROM _m WHERE {win})", [rid])
        if old:
            con.execute("CREATE OR REPLACE TEMP TABLE _r AS SELECT path_key FROM files "
                        f"WHERE rule_id IN ({oldlist})")
            _reresolve(con)

    out: dict[str, Any] = {
        "preview" if preview else "committed": True,
        "to": dest,
        "matched": {"files": m_n, "bytes": m_b},
        "placed": {"files": w_n, "bytes": w_b},
        "shape": {"extensions": exts, "dates": [t0, t1], "folders": dirs},
        "examples": examples,
    }
    if old:
        out["replaced_earlier_rule"] = True
    if taken:
        out["taken_from"] = taken
    if held:
        out["kept_by_stronger_rules"] = held
    if warnings:
        out["warnings"] = warnings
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
    out: dict[str, Any] = {"removed": match, "files_released": n}
    if not preview:
        con.execute(f"UPDATE rules SET active = FALSE WHERE rule_id IN ({oldlist})")
        con.execute("CREATE OR REPLACE TEMP TABLE _r AS SELECT path_key FROM files "
                    f"WHERE rule_id IN ({oldlist})")
        _reresolve(con)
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
    print(json.dumps({"ingested": n, **_job(con)}, indent=2, default=str))


def _load_inventory(con, files_csv: str, replace: bool = False) -> int:
    src = Path(norm(files_csv))
    if replace:
        con.execute("DELETE FROM files")
    sql = ("INSERT OR REPLACE INTO files "
           "(path,path_key,parent_dir,parent_key,name,stem,ext,size,mtime,ctime,depth) "
           "VALUES (?,?,?,?,?,?,?,?,?,?,?)")
    n, batch = 0, []
    with src.open("r", encoding="utf-8-sig", newline="", errors="replace") as fh:
        reader = csv.DictReader(fh)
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
            batch.append((f["path"], f["path_key"], f["parent_dir"], f["parent_key"], f["name"],
                          f["stem"], f["ext"], size, _ts(row.get(mcol) if mcol else None),
                          _ts(row.get(ccol) if ccol else None), f["depth"]))
            if len(batch) >= 5000:
                con.executemany(sql, batch)
                n += len(batch)
                batch.clear()
    if batch:
        con.executemany(sql, batch)
        n += len(batch)
    # rules outlive the inventory: re-apply them to whatever was loaded
    con.execute("CREATE OR REPLACE TEMP TABLE _r AS SELECT path_key FROM files")
    _reresolve(con)
    return n


def _export(out_path: str) -> None:
    con = db(autobuild=False)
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
    print(json.dumps({"written": norm(out_path), **_job(con)}, indent=2, default=str))


def main() -> None:
    args = sys.argv[1:]
    if args[:1] == ["ingest"] and len(args) > 1:
        _ingest(args[1], replace="--replace" in args)
        return
    if args[:1] == ["export"] and len(args) > 1:
        _export(args[1])
        return
    try:
        mcp.run()
    finally:
        EXIFTOOL.close()


if __name__ == "__main__":
    main()
