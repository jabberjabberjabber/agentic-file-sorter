"""Typed query builder.

The transcript that motivated this server burned roughly a dozen round trips
on `startswith` vs `starts_with`, on backslash escaping inside a LIKE pattern,
and on `min('Date Modified')` quoting a string literal. None of that was
indexing work.

So: no SQL string ever crosses the tool boundary. Predicates are named
parameters, values are bound (never interpolated), and column names are drawn
from a fixed whitelist. Aggregates are the default shape; returning rows is
the exception and is capped hard.
"""

from __future__ import annotations

from typing import Any, Literal

from .config import CONFIG
from .db import connect, prefix_key, rows_to_dicts

GroupBy = Literal[
    "none",
    "parent_dir",
    "top_level_under_prefix",
    "ext",
    "doc_type",
    "unit_id",
    "status",
    "depth",
    "mtime_day",
    "mtime_hour",
    "mtime_month",
    "stem_prefix",
]

_GROUP_SQL: dict[str, str] = {
    "parent_dir": "f.parent_dir",
    "ext": "coalesce(f.ext, '(none)')",
    "doc_type": "coalesce(x.doc_type, '(unextracted)')",
    "unit_id": "coalesce(f.unit_id, '(unassigned)')",
    "status": "f.status",
    "depth": "CAST(f.depth AS VARCHAR)",
    "mtime_day": "CAST(date_trunc('day', f.mtime) AS VARCHAR)",
    "mtime_hour": "CAST(date_trunc('hour', f.mtime) AS VARCHAR)",
    "mtime_month": "CAST(date_trunc('month', f.mtime) AS VARCHAR)",
    # first 12 chars of the stem: catches DSC_0032 / IMG_ / page835 families
    "stem_prefix": "lower(substr(f.stem, 1, 12))",
}

ROW_COLUMNS = (
    "f.path, f.name, f.ext, f.size, f.mtime, f.status, f.unit_id, "
    "x.doc_type, x.subject, x.confidence"
)


class QueryError(ValueError):
    pass


def _where(
    *,
    path_prefix: str | None,
    direct_children_only: bool,
    name_regex: str | None,
    name_in: list[str] | None,
    stem_prefix: str | None,
    ext: list[str] | None,
    mtime_from: str | None,
    mtime_to: str | None,
    size_min: int | None,
    size_max: int | None,
    status: str | None,
    unit_id: str | None,
    unassigned: bool | None,
    doc_type: list[str] | None,
    has_facts: bool | None,
) -> tuple[list[str], list[Any]]:
    w: list[str] = []
    p: list[Any] = []

    if path_prefix:
        pk = prefix_key(path_prefix)
        w.append("starts_with(f.path_key, ?)")
        p.append(pk)
        if direct_children_only:
            # no further separator after the prefix
            w.append("position('/' IN substr(f.path_key, ?)) = 0")
            p.append(len(pk) + 1)
    elif direct_children_only:
        raise QueryError("direct_children_only requires path_prefix.")

    if name_regex:
        w.append("regexp_matches(f.name, ?)")
        p.append(name_regex)
    if name_in:
        w.append("lower(f.name) IN (" + ",".join("?" * len(name_in)) + ")")
        p.extend(n.lower() for n in name_in)
    if stem_prefix:
        w.append("starts_with(lower(f.stem), ?)")
        p.append(stem_prefix.lower())
    if ext:
        w.append("f.ext IN (" + ",".join("?" * len(ext)) + ")")
        p.extend(e.lower().lstrip(".") for e in ext)
    if mtime_from:
        w.append("f.mtime >= CAST(? AS TIMESTAMP)")
        p.append(mtime_from)
    if mtime_to:
        w.append("f.mtime <= CAST(? AS TIMESTAMP)")
        p.append(mtime_to)
    if size_min is not None:
        w.append("f.size >= ?")
        p.append(size_min)
    if size_max is not None:
        w.append("f.size <= ?")
        p.append(size_max)
    if status:
        w.append("f.status = ?")
        p.append(status)
    if unit_id:
        w.append("f.unit_id = ?")
        p.append(unit_id)
    if unassigned is True:
        w.append("f.unit_id IS NULL")
    elif unassigned is False:
        w.append("f.unit_id IS NOT NULL")
    if doc_type:
        w.append("x.doc_type IN (" + ",".join("?" * len(doc_type)) + ")")
        p.extend(doc_type)
    if has_facts is True:
        w.append("x.path IS NOT NULL")
    elif has_facts is False:
        w.append("x.path IS NULL")

    return w, p


def run(
    *,
    group_by: GroupBy = "none",
    select: Literal["aggregate", "rows"] = "aggregate",
    order_by: Literal["count", "bytes", "key", "mtime_min"] = "count",
    descending: bool = True,
    limit: int = 50,
    path_prefix: str | None = None,
    direct_children_only: bool = False,
    name_regex: str | None = None,
    name_in: list[str] | None = None,
    stem_prefix: str | None = None,
    ext: list[str] | None = None,
    mtime_from: str | None = None,
    mtime_to: str | None = None,
    size_min: int | None = None,
    size_max: int | None = None,
    status: str | None = None,
    unit_id: str | None = None,
    unassigned: bool | None = None,
    doc_type: list[str] | None = None,
    has_facts: bool | None = None,
) -> dict[str, Any]:
    con = connect()
    w, p = _where(
        path_prefix=path_prefix,
        direct_children_only=direct_children_only,
        name_regex=name_regex,
        name_in=name_in,
        stem_prefix=stem_prefix,
        ext=ext,
        mtime_from=mtime_from,
        mtime_to=mtime_to,
        size_min=size_min,
        size_max=size_max,
        status=status,
        unit_id=unit_id,
        unassigned=unassigned,
        doc_type=doc_type,
        has_facts=has_facts,
    )
    join = "FROM files f LEFT JOIN file_facts x ON x.path = f.path"
    where = (" WHERE " + " AND ".join(w)) if w else ""

    total, total_bytes = con.execute(
        f"SELECT count(*), coalesce(sum(f.size),0) {join}{where}", p
    ).fetchone()

    out: dict[str, Any] = {"matched_files": total, "matched_bytes": total_bytes}

    # ---- aggregate over a grouping key -------------------------------
    if group_by != "none":
        if group_by == "top_level_under_prefix":
            if not path_prefix:
                raise QueryError("top_level_under_prefix requires path_prefix.")
            pk = prefix_key(path_prefix)
            gexpr = (
                "CASE WHEN position('/' IN substr(f.path, ?)) = 0 "
                "THEN '(files at root)' "
                "ELSE substr(f.path, ?, position('/' IN substr(f.path, ?)) - 1) END"
            )
            gparams = [len(pk) + 1, len(pk) + 1, len(pk) + 1]
        else:
            gexpr, gparams = _GROUP_SQL[group_by], []

        order = {
            "count": "files",
            "bytes": "bytes",
            "key": "grp",
            "mtime_min": "mtime_min",
        }[order_by]
        lim = min(int(limit), CONFIG.max_groups)
        sql = (
            f"SELECT {gexpr} AS grp, count(*) AS files, coalesce(sum(f.size),0) AS bytes, "
            "min(f.mtime) AS mtime_min, max(f.mtime) AS mtime_max, "
            "round(date_diff('minute', min(f.mtime), max(f.mtime)) / 60.0, 2) AS mtime_span_hours, "
            "count(DISTINCT f.ext) AS distinct_exts, "
            "count(x.path) AS extracted, "
            "count(DISTINCT f.unit_id) AS units "
            f"{join}{where} GROUP BY grp "
            f"ORDER BY {order} {'DESC' if descending else 'ASC'} LIMIT {lim}"
        )
        cur = con.execute(sql, gparams + p)
        groups = rows_to_dicts(cur)
        # mtime span is the strongest latent unit signal in a dump directory
        for g in groups:
            for k in ("mtime_min", "mtime_max"):
                if g[k] is not None:
                    g[k] = str(g[k])
        out["group_by"] = group_by
        out["groups"] = groups
        out["groups_truncated"] = len(groups) >= lim
        return out

    # ---- raw rows, capped --------------------------------------------
    if select == "rows":
        lim = min(int(limit), CONFIG.max_rows)
        if total > lim:
            out["truncated"] = True
            out["hint"] = (
                f"{total} files match but only {lim} rows are returned. "
                "Row listings are capped on purpose. Use group_by to see the "
                "shape of this set, or narrow the predicate."
            )
        order_sql = {
            "count": "f.path",
            "key": "f.path",
            "bytes": "f.size DESC",
            "mtime_min": "f.mtime",
        }[order_by]
        cur = con.execute(
            f"SELECT {ROW_COLUMNS} {join}{where} ORDER BY {order_sql} LIMIT {lim}", p
        )
        rows = rows_to_dicts(cur)
        for r in rows:
            if r.get("mtime") is not None:
                r["mtime"] = str(r["mtime"])
        out["rows"] = rows
        return out

    # ---- bare count ---------------------------------------------------
    out["hint"] = "Set group_by to see structure, or select='rows' for a capped sample."
    return out


def resolve_rule(rule: dict[str, Any]) -> list[str]:
    """Turn a declarative MemberRule into concrete paths. Unbounded on purpose
    -- this result is written to the DB, not returned to the model."""
    con = connect()
    w, p = _where(
        path_prefix=rule.get("path_prefix"),
        direct_children_only=False,
        name_regex=rule.get("name_regex"),
        name_in=None,
        stem_prefix=None,
        ext=rule.get("ext"),
        mtime_from=rule.get("mtime_from"),
        mtime_to=rule.get("mtime_to"),
        size_min=None,
        size_max=None,
        status=None,
        unit_id=None,
        unassigned=None,
        doc_type=None,
        has_facts=None,
    )
    for excl in rule.get("exclude_path_prefix") or []:
        w.append("NOT starts_with(f.path_key, ?)")
        p.append(prefix_key(excl))
    if not w:
        raise QueryError("member_rule must constrain something; refusing to match all files.")
    where = " WHERE " + " AND ".join(w)
    rows = con.execute(f"SELECT f.path FROM files f{where}", p).fetchall()
    return [r[0] for r in rows]
