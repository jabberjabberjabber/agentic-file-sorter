"""DuckDB store.

Two jobs beyond persistence:

1. Normalise on ingest. Columns become snake_case, timestamps become real
   TIMESTAMPs, separators become '/', and a lowercased `path_key` is stored
   for case-insensitive matching. The agent never writes `"Date Modified"`
   or wrestles with backslash escaping again.
2. Precompute the columns that turn expensive string surgery into a plain
   GROUP BY: parent_dir, stem, ext, depth.
"""

from __future__ import annotations

import re
import threading
from pathlib import Path
from typing import Any

import duckdb

from .config import CONFIG

_LOCK = threading.RLock()
_CON: duckdb.DuckDBPyConnection | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    path        TEXT PRIMARY KEY,
    path_key    TEXT NOT NULL,
    parent_dir  TEXT NOT NULL,
    parent_key  TEXT NOT NULL,
    name        TEXT NOT NULL,
    stem        TEXT NOT NULL,
    ext         TEXT,
    size        BIGINT,
    mtime       TIMESTAMP,
    ctime       TIMESTAMP,
    depth       INTEGER,
    status      TEXT DEFAULT 'pending',
    claimed_at  TIMESTAMP,
    unit_id     TEXT
);
-- No secondary indexes on `files`, deliberately. DuckDB's ART indexes only
-- serve equality point lookups and constraint enforcement; every query here is
-- an aggregate or a prefix scan, which uses zone maps instead. Worse, the
-- `INSERT OR REPLACE` ingest path leaves ART entries out of step with the
-- table, and the next `UPDATE files SET unit_id = ...` then dies with
-- "FATAL Error: Failed to delete all rows from index" -- fatal meaning the
-- whole connection is poisoned, not just that statement. That is what made
-- record_unit unusable. Dropped here so existing databases are repaired too.
DROP INDEX IF EXISTS files_parent;
DROP INDEX IF EXISTS files_status;
DROP INDEX IF EXISTS files_unit;
DROP INDEX IF EXISTS files_ext;

CREATE TABLE IF NOT EXISTS file_facts (
    path              TEXT PRIMARY KEY,
    doc_type          TEXT,
    subject           TEXT,
    keywords          TEXT[],
    entities          TEXT[],
    dates_mentioned   TEXT[],
    adjacency_signals TEXT[],
    anomalies         TEXT[],
    confidence        TEXT,
    method            TEXT,          -- xberg_text | xberg_llm | vision | name_only
    ocr_forced        BOOLEAN DEFAULT FALSE,
    languages         TEXT[],
    content_chars     BIGINT,
    extracted_at      TIMESTAMP DEFAULT current_timestamp
);
DROP INDEX IF EXISTS facts_type;

CREATE TABLE IF NOT EXISTS embeddings (
    path       TEXT PRIMARY KEY,
    vector     FLOAT[],
    source     TEXT,          -- what text was embedded: subject | keywords | content_head
    created_at TIMESTAMP DEFAULT current_timestamp
);

CREATE TABLE IF NOT EXISTS file_metadata (
    path        TEXT PRIMARY KEY,
    tags        JSON,
    extracted_at TIMESTAMP DEFAULT current_timestamp
);

CREATE TABLE IF NOT EXISTS units (
    unit_id     TEXT PRIMARY KEY,
    label       TEXT NOT NULL,
    unit_type   TEXT NOT NULL,
    root        TEXT NOT NULL,
    confidence  TEXT NOT NULL,
    evidence    TEXT[] NOT NULL,
    member_rule JSON,
    suggested_destination TEXT,
    notes       TEXT,
    file_count  BIGINT DEFAULT 0,
    byte_count  BIGINT DEFAULT 0,
    revision    INTEGER DEFAULT 1,
    active      BOOLEAN DEFAULT TRUE,
    created_at  TIMESTAMP DEFAULT current_timestamp,
    updated_at  TIMESTAMP DEFAULT current_timestamp
);

CREATE TABLE IF NOT EXISTS decisions (
    decision_id BIGINT,
    subject_ref TEXT NOT NULL,
    verdict     TEXT NOT NULL,
    rationale   TEXT NOT NULL,
    source      TEXT NOT NULL,
    changed     TEXT,
    created_at  TIMESTAMP DEFAULT current_timestamp
);
CREATE SEQUENCE IF NOT EXISTS decision_seq START 1;

CREATE TABLE IF NOT EXISTS dir_notes (
    dir_key    TEXT PRIMARY KEY,
    dir_path   TEXT NOT NULL,
    strategy   TEXT NOT NULL,
    rationale  TEXT,
    updated_at TIMESTAMP DEFAULT current_timestamp
);

CREATE TABLE IF NOT EXISTS budget (
    k TEXT PRIMARY KEY,
    v BIGINT
);
"""


def connect() -> duckdb.DuckDBPyConnection:
    """The one connection, reopened if a fatal error has poisoned it.

    A DuckDB FatalException invalidates the whole connection, not just the
    failing statement: every later tool call would return 'connection is
    invalidated' until the server was restarted. One cheap probe per call
    turns that into a self-healing reconnect."""
    global _CON
    with _LOCK:
        if _CON is not None:
            try:
                _CON.execute("SELECT 1").fetchone()
            except Exception:
                try:
                    _CON.close()
                except Exception:
                    pass
                _CON = None
        if _CON is None:
            CONFIG.db_path.parent.mkdir(parents=True, exist_ok=True)
            _CON = duckdb.connect(str(CONFIG.db_path))
            _CON.execute(SCHEMA)
        return _CON


# ---------------------------------------------------------------- paths


def norm(p: str) -> str:
    """Normalise a path for storage. Forward slashes, no trailing slash,
    case preserved."""
    s = str(p).strip().strip('"').replace("\\", "/")
    while "//" in s[2:]:
        s = s[:2] + s[2:].replace("//", "/")
    if len(s) > 3 and s.endswith("/"):
        s = s[:-1]
    return s


def key(p: str) -> str:
    """Case-insensitive match key. Windows trees are case-insensitive and the
    inventory CSV, the vision model and the user will all disagree on case."""
    return norm(p).lower()


def prefix_key(p: str) -> str:
    """Directory prefix key with a guaranteed trailing slash, so that
    `/docs/paper` does not accidentally match `/docs/papers_old`."""
    k = key(p)
    return k if k.endswith("/") else k + "/"


def split_path(p: str) -> dict[str, Any]:
    n = norm(p)
    pp = Path(n)
    parent = norm(str(pp.parent)) if str(pp.parent) not in (".", "") else ""
    ext = pp.suffix.lower().lstrip(".") or None
    return {
        "path": n,
        "path_key": key(n),
        "parent_dir": parent,
        "parent_key": key(parent),
        "name": pp.name,
        "stem": pp.stem,
        "ext": ext,
        "depth": n.count("/"),
    }


def in_scope(p: str) -> bool:
    """Is this path inside the tree this instance was started on?

    Always armed now that source_root defaults to the invocation directory. The
    root itself counts as in scope, not just its children, so a survey of the
    tree top does not trip the guard.
    """
    root = prefix_key(str(CONFIG.source_root))
    return key(p) == root.rstrip("/") or key(p).startswith(root)


# ---------------------------------------------------------------- helpers

_IDENT = re.compile(r"[^a-z0-9]+")


def snake(col: str) -> str:
    return _IDENT.sub("_", col.strip().lower()).strip("_")


def rows_to_dicts(cur: duckdb.DuckDBPyConnection) -> list[dict[str, Any]]:
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def bump(counter: str, n: int = 1) -> int:
    con = connect()
    con.execute(
        "INSERT INTO budget VALUES (?, ?) ON CONFLICT (k) DO UPDATE SET v = budget.v + ?",
        [counter, n, n],
    )
    return con.execute("SELECT v FROM budget WHERE k = ?", [counter]).fetchone()[0]


def budget_block() -> dict[str, Any]:
    """Returned on every tool response. The agent needs to see the meter, not
    be stopped by it -- the observed failure mode was aimless drift, not
    deliberate overspend."""
    con = connect()
    vals = dict(con.execute("SELECT k, v FROM budget").fetchall())
    calls = vals.get("calls", 0)
    extractions = vals.get("extractions", 0)
    b = {
        "calls_used": calls,
        "calls_budget": CONFIG.budget_calls,
        "extractions_used": extractions,
        "extractions_budget": CONFIG.budget_extractions,
    }
    if extractions > CONFIG.budget_extractions:
        b["OVER_BUDGET"] = (
            f"{extractions - CONFIG.budget_extractions} extractions over budget. "
            "Switch to aggregates and sampling; stop per-file reads."
        )
    elif calls > CONFIG.budget_calls:
        b["OVER_BUDGET"] = "Call budget exceeded. Close out units with what you have."
    return b
