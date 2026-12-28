"""Tools for a GUI watching the run, not for the model.

Registered only when FIDX_UI=1, so an ordinary MCP client never lists them.
A GUI client that does set it must also keep them out of the tool list it
sends to the model: the model should see exactly the three tools it always
has. Read-only apart from ui_export, which writes a plan CSV where told.
"""

from __future__ import annotations

from typing import Any

from .db import key, norm, rows_to_dicts
from .server import _aliases, _expand, _score, _write_plan, db, mcp


@mcp.tool()
def ui_plan() -> dict[str, Any]:
    """Every active rule, and every assigned file with the rule that owns it."""
    con = db()
    al = _aliases(con)
    rules = []
    for rid, match, dest, base, why, pri in con.execute(
            "SELECT rule_id, match, dest, base, why, priority FROM rules WHERE active "
            "ORDER BY rule_id").fetchall():
        try:
            exp = _expand(dest, al)
        except ValueError:
            exp = "!UNKNOWN/" + dest
        rules.append({"id": rid, "match": match, "dest": dest, "expanded": exp,
                      "base": base.rstrip("/"), "why": why, "priority": pri})
    files = con.execute("SELECT path, rule_id FROM files WHERE rule_id IS NOT NULL").fetchall()
    return {"rules": rules, "files": [list(r) for r in files], "aliases": al}


@mcp.tool()
def ui_facts(folder: str) -> dict[str, Any]:
    """What extraction learned about the files directly in a folder."""
    con = db()
    k = key(norm(folder))
    facts = rows_to_dicts(con.execute(
        "SELECT f.name, x.doc_type, x.subject, x.keywords, x.method, x.languages, "
        "x.confidence FROM files f JOIN file_facts x ON x.path = f.path "
        "WHERE f.parent_key = ? ORDER BY lower(f.name) LIMIT 300", [k]))
    tags = rows_to_dicts(con.execute(
        "SELECT f.name, CAST(m.tags AS VARCHAR) tags FROM files f "
        "JOIN file_metadata m ON m.path = f.path WHERE f.parent_key = ? "
        "ORDER BY lower(f.name) LIMIT 300", [k]))
    return {"facts": facts, "tags": tags}


@mcp.tool()
def ui_estimate() -> dict[str, Any]:
    """Findability in full: both scores, where the cost is, per proposed folder."""
    from . import score as sc
    r = _score(db())
    now, before = r["now"], r["before"]
    heat = {k: round(v * 100, 3) for k, v in now["lost"].most_common(3000) if v > 0}
    return {"score": round(now["score"], 1), "band": sc.band(now["score"], before["score"]),
            "original": round(before["score"], 1), "mean_bits": round(now["mean_bits"], 2),
            "original_bits": round(before["mean_bits"], 2), "floor_bits": round(now["floor_bits"], 2),
            "placed": r["placed"], "total": r["total"], "weakest": sc.weakest(now, 8, r["made"]),
            "heat": heat}


@mcp.tool()
def ui_export(out_path: str) -> dict[str, Any]:
    """Write the plan CSV (path, size, new_path, rule) for the mirror builder."""
    _write_plan(db(), out_path)
    return {"written": norm(out_path)}
