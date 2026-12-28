"""Runtime configuration.

The tree being indexed is discovered, not configured. A server instance works
on the directory it was started in, and keeps that tree's index inside it:

    <invocation directory>/index/file_index.duckdb

So pointing this at a new tree is `cd` and start the agent there -- no config
edit, no second server entry, and no risk of one tree's units being written
into another tree's index. Every FIDX_* variable below is still honoured as an
override, but none of them is required, and pinning FIDX_DB or FIDX_SOURCE_ROOT
in an MCP client config defeats the whole arrangement: it welds one server to
one tree forever. Pin only the things that really are machine-wide, like where
exiftool lives.

Note for MCP client configs: do NOT set `cwd` on the server entry either. That
is the invocation directory this module reads, and overriding it pins the tree
just as firmly as FIDX_DB does. If the launcher needs to know where the code
lives, tell it that separately -- `uv run --project <repo> agentic-file-sorter`
resolves the package without touching the working directory.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def source_root() -> Path:
    """The tree this instance indexes: $FIDX_SOURCE_ROOT, else where we started.

    Resolved once, at import, because an MCP server is a long-lived process and
    a root that shifted under the agent mid-session would silently split one
    logical index across two trees.
    """
    env = os.environ.get("FIDX_SOURCE_ROOT")
    return Path(env).expanduser().resolve() if env else Path.cwd().resolve()


def _db_path() -> Path:
    """Index location: $FIDX_DB, else `index/` inside the tree it describes.

    Keeping it in the tree is what makes the tree portable and what makes two
    concurrent servers on two directories safe. It also means the answer to
    "which index is this" is always "the one under the folder I am looking at".
    """
    env = os.environ.get("FIDX_DB")
    if env:
        return Path(env).expanduser()
    return source_root() / "index" / "file_index.duckdb"


@dataclass(frozen=True)
class Config:
    # --- storage -------------------------------------------------------
    db_path: Path = field(default_factory=_db_path)

    # Root the index is scoped to. Any path outside this is rejected by the
    # extraction tools -- the agent cannot be talked into reading /etc/shadow.
    # Defaults to the invocation directory, so the guard is always armed; it
    # used to default to None, which silently meant "the whole filesystem".
    source_root: Path = field(default_factory=source_root)

    # --- external binaries ---------------------------------------------
    exiftool: str = field(default_factory=lambda: os.environ.get("FIDX_EXIFTOOL", "exiftool"))

    # Everything CLI. Builds the inventory when a tool finds no index yet.
    es: str = field(default_factory=lambda: os.environ.get("FIDX_ES", "es.exe"))
    es_timeout: int = field(default_factory=lambda: _int("FIDX_ES_TIMEOUT", 600))

    # xberg CLI, used for `embed` (the embedding surface is a CLI command).
    # Text/keyword/OCR extraction goes through the Python binding.
    xberg_cli: str = field(default_factory=lambda: os.environ.get("FIDX_XBERG", "xberg"))

    # --- xberg extraction -----------------------------------------------
    keyword_algorithm: str = field(
        default_factory=lambda: os.environ.get("FIDX_KEYWORD_ALGO", "yake")
    )
    keyword_language: str = field(
        default_factory=lambda: os.environ.get("FIDX_KEYWORD_LANG", "en")
    )
    embed_preset: str = field(
        default_factory=lambda: os.environ.get("FIDX_EMBED_PRESET", "balanced")
    )
    embed_chars: int = field(default_factory=lambda: _int("FIDX_EMBED_CHARS", 2000))

    # --- identification model -------------------------------------------
    # Used in text mode by default (xberg has already produced the text) and
    # in vision mode only for images with no extractable text.
    vision_base_url: str = field(
        default_factory=lambda: os.environ.get(
            "FIDX_VISION_URL", "http://grace:5002/v1"
        )
    )
    vision_model: str = field(
        default_factory=lambda: os.environ.get("FIDX_VISION_MODEL", "Qwen3.5-2B")
    )
    vision_api_key: str = field(
        default_factory=lambda: os.environ.get("FIDX_VISION_KEY", "not-needed")
    )
    vision_timeout: int = field(default_factory=lambda: _int("FIDX_VISION_TIMEOUT", 180))
    vision_image_px: int = field(default_factory=lambda: _int("FIDX_VISION_PX", 1024))
    # Characters of xberg-extracted text sent to the model in text mode.
    llm_text_chars: int = field(default_factory=lambda: _int("FIDX_LLM_TEXT_CHARS", 6000))
    llm_max_tokens: int = field(default_factory=lambda: _int("FIDX_LLM_MAX_TOKENS", 700))
    # Reasoning models spend the whole budget thinking and return empty content;
    # file identification is one-shot classification, so thinking is off by
    # default. Set FIDX_LLM_THINKING=1 if the backend needs it.
    llm_thinking: bool = field(
        default_factory=lambda: os.environ.get("FIDX_LLM_THINKING", "0").lower()
        in ("1", "true", "yes")
    )

    # --- guard rails ----------------------------------------------------
    # Row-returning queries are capped hard. A coordinator that wants more
    # than this wants an aggregate instead.
    max_rows: int = field(default_factory=lambda: _int("FIDX_MAX_ROWS", 200))
    max_groups: int = field(default_factory=lambda: _int("FIDX_MAX_GROUPS", 400))
    max_batch: int = field(default_factory=lambda: _int("FIDX_MAX_BATCH", 50))

    # Extraction has to stay cheap enough to call casually. A sample is useless
    # if it can hang the session: one 2 GB disk image or one pathological PDF
    # used to take the whole `inspect` call down with it. Big files are skipped
    # outright, and the rest go in small chunks so a stall costs one chunk.
    max_extract_mb: int = field(default_factory=lambda: _int("FIDX_MAX_EXTRACT_MB", 64))
    extract_chunk: int = field(default_factory=lambda: _int("FIDX_EXTRACT_CHUNK", 4))
    extract_timeout: int = field(default_factory=lambda: _int("FIDX_EXTRACT_TIMEOUT", 90))

    # Rules placing no more than this many files list every match in the
    # response; above it, only a few examples. A silent wrong inclusion in a
    # pattern is the expensive mistake, and it is only visible in the list.
    max_match_list: int = field(default_factory=lambda: _int("FIDX_MAX_MATCH_LIST", 100))

    # Soft budget. Exceeding it does not block, it just makes the overage
    # loud in every subsequent tool response.
    budget_extractions: int = field(default_factory=lambda: _int("FIDX_BUDGET_EXTRACT", 10000))
    budget_calls: int = field(default_factory=lambda: _int("FIDX_BUDGET_CALLS", 12000))

    # Field length caps applied to model output before it is stored.
    max_subject_chars: int = 240
    max_keywords: int = 8
    max_evidence_items: int = 6


CONFIG = Config()
