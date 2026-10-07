#!/usr/bin/env python
"""Move files on disk into the unit layout the index has decided on.

This is the step where the index stops being an opinion and starts touching
the filesystem, so the defaults are the cautious ones:

  * nothing moves without --apply; the default run prints the plan and writes
    it to a manifest so you can read it before committing
  * nothing is ever overwritten -- a destination that already exists is
    renamed, skipped or aborted on, never clobbered
  * every move is recorded to a CSV manifest, and --undo replays that manifest
    backwards, so a bad run is reversible without guesswork
  * the index is rewritten to the new paths in the same run, because an index
    full of paths that no longer exist is worse than no index

Destination layout, by default, is:

    <dest_root>/<suggested_destination or unit_id>/<path relative to unit root>

Relative structure under the unit root is preserved. That is the conservative
choice: it cannot collide, it is reversible by inspection, and it keeps the
folder shape that made the coordinator call it a unit in the first place. Use
--layout flat if you want every member dropped in one directory.

Usage:

    python scripts/move_by_index.py path/to/sorted --db path/to/index/file_index.duckdb
    python scripts/move_by_index.py path/to/sorted --unit paper-scans --apply
    python scripts/move_by_index.py --undo moves-20260917-141233.csv --apply
"""

from __future__ import annotations

import argparse
import csv
import os
import shutil
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath

import duckdb

def default_db() -> tuple[Path, str]:
    """Find the index the same way the server does, and say how it was found.

    The server takes FIDX_DB from the MCP client config and falls back to
    ./index/file_index.duckdb relative to whatever launched it. This script is
    launched by hand from an arbitrary directory, so it cannot rely on that CWD
    -- but it must not invent a *different* index either. Order of preference:

      1. --db, if given
      2. $FIDX_DB, so a configured server and this script agree by construction
      3. ./index/file_index.duckdb, matching the server default when the CWD
         does happen to be the working root
      4. the layout this repo ships in: <repo>/../index/file_index.duckdb

    Only 4 depends on where the script physically sits, and it is the last
    resort, not the assumption.
    """
    env = os.environ.get("FIDX_DB")
    if env:
        return Path(env).expanduser(), "$FIDX_DB"
    cwd_default = Path("index/file_index.duckdb")
    if cwd_default.exists():
        return cwd_default.resolve(), "./index/file_index.duckdb (server default)"
    return (Path(__file__).resolve().parents[2] / "index" / "file_index.duckdb",
            "repo layout")


# --------------------------------------------------------------------- model


@dataclass
class Move:
    unit_id: str
    src: str
    dst: str
    size: int = 0
    status: str = "planned"  # planned | moved | copied | skipped | failed
    error: str = ""


@dataclass
class Plan:
    moves: list[Move] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


# ----------------------------------------------------------------- planning


def _norm(p: str) -> str:
    return str(p).strip().replace("\\", "/").rstrip("/")


def _relative_under(path: str, root: str) -> PurePosixPath:
    """Path of `path` relative to its unit root.

    A rule-based unit can legitimately collect files from outside its declared
    root (that is what exclude_path_prefix and name_regex are for). Falling
    back to the bare filename keeps those files in the plan instead of dropping
    them; the collision pass below is what stops two of them landing on top of
    each other.
    """
    p, r = PurePosixPath(_norm(path)), PurePosixPath(_norm(root))
    try:
        return p.relative_to(r)
    except ValueError:
        return PurePosixPath(p.name)


def _unit_folder(unit_id: str, suggested: str | None) -> PurePosixPath:
    dest = _norm(suggested) if suggested else unit_id
    # a suggested_destination written by the coordinator is a relative layout
    # hint, not an absolute path; strip any drive or leading slash it carries
    parts = [x for x in PurePosixPath(dest).parts if x not in ("/", "\\") and ":" not in x]
    return PurePosixPath(*parts) if parts else PurePosixPath(unit_id)


def build_plan(con: duckdb.DuckDBPyConnection, args: argparse.Namespace) -> Plan:
    where = ["f.unit_id IS NOT NULL", "u.active"]
    params: list[object] = []
    if args.unit:
        where.append("f.unit_id IN (" + ",".join("?" * len(args.unit)) + ")")
        params.extend(args.unit)
    if args.path_prefix:
        where.append("starts_with(f.path_key, ?)")
        params.append(_norm(args.path_prefix).lower() + "/")

    rows = con.execute(
        "SELECT f.path, f.size, u.unit_id, u.root, u.suggested_destination "
        "FROM files f JOIN units u ON u.unit_id = f.unit_id "
        f"WHERE {' AND '.join(where)} ORDER BY u.unit_id, f.path",
        params,
    ).fetchall()

    plan = Plan()
    dest_root = PurePosixPath(_norm(args.dest_root))

    for src, size, unit_id, root, suggested in rows:
        folder = _unit_folder(unit_id, suggested)
        rel = PurePosixPath(_relative_under(src, root).name) if args.layout == "flat" \
            else _relative_under(src, root)
        plan.moves.append(
            Move(unit_id=unit_id, src=_norm(src), dst=str(dest_root / folder / rel),
                 size=size or 0)
        )

    if args.include_unassigned:
        w2 = ["f.unit_id IS NULL"]
        p2: list[object] = []
        if args.path_prefix:
            w2.append("starts_with(f.path_key, ?)")
            p2.append(_norm(args.path_prefix).lower() + "/")
        for (src, size) in con.execute(
            f"SELECT f.path, f.size FROM files f WHERE {' AND '.join(w2)} ORDER BY f.path", p2
        ).fetchall():
            plan.moves.append(Move(
                unit_id="(unassigned)", src=_norm(src),
                dst=str(dest_root / args.unassigned_folder / PurePosixPath(_norm(src)).name),
                size=size or 0))

    return plan


# ---------------------------------------------------------------- preflight


def preflight(plan: Plan, args: argparse.Namespace) -> None:
    """Resolve collisions and record everything that would fail, before the
    first byte moves. A half-completed move is the expensive failure here."""
    taken: dict[str, str] = {}          # lowercased dst -> src that claimed it
    dest_root = Path(_norm(args.dest_root))

    for m in plan.moves:
        if not Path(m.src).exists():
            m.status, m.error = "failed", "source missing on disk"
            plan.problems.append(f"missing source: {m.src}")
            continue

        dst = m.dst
        clash = taken.get(dst.lower()) or (Path(dst).exists() and "on disk")
        if clash:
            if args.on_collision == "fail":
                m.status, m.error = "failed", f"destination exists ({clash})"
                plan.problems.append(f"collision: {dst} <- {m.src}")
                continue
            if args.on_collision == "skip":
                m.status, m.error = "skipped", f"destination exists ({clash})"
                continue
            stem, suffix = PurePosixPath(dst).stem, PurePosixPath(dst).suffix
            parent = str(PurePosixPath(dst).parent)
            n = 2
            while True:
                cand = f"{parent}/{stem}__{n}{suffix}"
                if cand.lower() not in taken and not Path(cand).exists():
                    break
                n += 1
            m.dst, m.error = cand, f"renamed to avoid collision with {clash}"
            dst = cand
        taken[dst.lower()] = m.src

    # cross-volume moves are copies, so they need room
    live = [m for m in plan.moves if m.status == "planned"]
    if live:
        same_volume = os.path.splitdrive(live[0].src)[0].lower() == \
            os.path.splitdrive(str(dest_root))[0].lower()
        if not same_volume:
            need = sum(m.size for m in live)
            anchor = dest_root
            while not anchor.exists() and anchor.parent != anchor:
                anchor = anchor.parent
            free = shutil.disk_usage(anchor).free
            if need > free:
                plan.problems.append(
                    f"cross-volume move needs {need/2**30:.1f} GiB but "
                    f"{free/2**30:.1f} GiB is free on {anchor}")


# ---------------------------------------------------------------- execution


def execute(plan: Plan, args: argparse.Namespace) -> None:
    op = shutil.copy2 if args.copy else shutil.move
    verb = "copied" if args.copy else "moved"
    for m in plan.moves:
        if m.status != "planned":
            continue
        try:
            Path(m.dst).parent.mkdir(parents=True, exist_ok=True)
            op(m.src, m.dst)
            m.status = verb
        except Exception as e:
            m.status, m.error = "failed", f"{type(e).__name__}: {e}"


def prune_empty_dirs(plan: Plan, stop_at: str | None) -> list[str]:
    """Remove directories the move emptied, walking up until something is left.

    Bounded by `stop_at` so a unit rooted three levels down cannot delete its
    way up to the drive letter."""
    pruned: list[str] = []
    limit = Path(_norm(stop_at)).resolve() if stop_at else None
    seen = {Path(m.src).parent for m in plan.moves if m.status == "moved"}
    for d in sorted(seen, key=lambda p: len(str(p)), reverse=True):
        cur = d
        while cur.exists() and cur.is_dir():
            if limit and limit not in (cur, *cur.parents):
                break
            if limit and cur.resolve() == limit:
                break
            if any(cur.iterdir()):
                break
            try:
                cur.rmdir()
                pruned.append(str(cur))
            except OSError:
                break
            cur = cur.parent
    return pruned


# ------------------------------------------------------------------ reindex

# every table that keys off the absolute path; all of them have to follow
PATH_TABLES = ("file_facts", "file_metadata", "embeddings")


def reindex(db: Path, pairs: list[tuple[str, str]]) -> str:
    """Point the index at the new locations.

    Done in one transaction against a staging table rather than row by row: the
    index holds thousands of members per unit and `files.path` is the primary
    key every satellite table joins on, so a partial rewrite would silently
    orphan facts.
    """
    if not pairs:
        return "nothing to reindex"
    try:
        con = duckdb.connect(str(db))
    except duckdb.IOException as e:
        return (f"index NOT updated -- database is locked ({e}). The files have "
                "already moved. Stop the MCP server, then re-run with "
                "--reindex-only <manifest> to bring the index up to date.")

    con.execute("BEGIN TRANSACTION")
    try:
        con.execute("CREATE OR REPLACE TEMP TABLE _moved (old_path TEXT, new_path TEXT)")
        con.executemany("INSERT INTO _moved VALUES (?,?)", pairs)
        con.execute("""
            UPDATE files SET
                path       = m.new_path,
                path_key   = lower(m.new_path),
                parent_dir = regexp_extract(m.new_path, '^(.*)/[^/]*$', 1),
                parent_key = lower(regexp_extract(m.new_path, '^(.*)/[^/]*$', 1)),
                depth      = length(m.new_path) - length(replace(m.new_path, '/', ''))
            FROM _moved m WHERE files.path = m.old_path
        """)
        for t in PATH_TABLES:
            con.execute(
                f"UPDATE {t} SET path = m.new_path FROM _moved m WHERE {t}.path = m.old_path")
        con.execute("COMMIT")
    except Exception as e:
        con.execute("ROLLBACK")
        con.close()
        return f"index NOT updated, rolled back: {type(e).__name__}: {e}"
    con.close()
    return f"index updated: {len(pairs)} paths rewritten"


# ----------------------------------------------------------------- manifest


MANIFEST_COLS = ["unit_id", "src", "dst", "size", "status", "error"]


def write_manifest(path: Path, plan: Plan) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=MANIFEST_COLS)
        w.writeheader()
        for m in plan.moves:
            w.writerow({"unit_id": m.unit_id, "src": m.src, "dst": m.dst,
                        "size": m.size, "status": m.status, "error": m.error})


def load_manifest(path: Path) -> list[Move]:
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        return [Move(unit_id=r["unit_id"], src=r["src"], dst=r["dst"],
                     size=int(r["size"] or 0), status=r["status"], error=r["error"])
                for r in csv.DictReader(fh)]


def do_undo(args: argparse.Namespace) -> int:
    entries = load_manifest(Path(args.undo))
    done = [m for m in entries if m.status in ("moved", "copied")]
    print(f"manifest: {len(entries)} rows, {len(done)} reversible")
    if not done:
        return 0

    reversed_plan = Plan(moves=[
        Move(unit_id=m.unit_id, src=m.dst, dst=m.src, size=m.size) for m in done
    ])
    for m in reversed_plan.moves:
        if not Path(m.src).exists():
            m.status, m.error = "failed", "file is not where the manifest says it is"
        elif Path(m.dst).exists():
            m.status, m.error = "skipped", "original path is occupied again"

    live = [m for m in reversed_plan.moves if m.status == "planned"]
    print(f"would restore {len(live)} file(s) to their original paths")
    for m in reversed_plan.moves:
        if m.status != "planned":
            print(f"  !! {m.status}: {m.src} ({m.error})")
    if not args.apply:
        print("\nDry run. Re-run with --apply to restore.")
        return 0

    args.copy = False
    execute(reversed_plan, args)
    restored = [m for m in reversed_plan.moves if m.status == "moved"]
    print(f"restored {len(restored)} file(s)")
    if not args.no_reindex:
        print(reindex(Path(args.db), [(m.src, m.dst) for m in restored]))
    return 0 if len(restored) == len(live) else 1


# --------------------------------------------------------------------- main


def summarise(plan: Plan, args: argparse.Namespace) -> None:
    by_unit: dict[str, list[Move]] = {}
    for m in plan.moves:
        by_unit.setdefault(m.unit_id, []).append(m)

    print(f"{'unit':<34} {'files':>7} {'size':>10}  destination")
    print("-" * 96)
    for unit, ms in sorted(by_unit.items(), key=lambda kv: -len(kv[1])):
        live = [m for m in ms if m.status == "planned"]
        gib = sum(m.size for m in live) / 2**30
        sample = PurePosixPath(live[0].dst).parent if live else "-"
        print(f"{unit:<34} {len(live):>7} {gib:>9.2f}G  {sample}")

    counts: dict[str, int] = {}
    for m in plan.moves:
        counts[m.status] = counts.get(m.status, 0) + 1
    print("-" * 96)
    print("totals:", ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    renamed = sum(1 for m in plan.moves if m.status == "planned" and "renamed" in m.error)
    if renamed:
        print(f"note: {renamed} file(s) will be renamed to avoid collisions")
    for p in plan.problems[:15]:
        print("  !!", p)
    if len(plan.problems) > 15:
        print(f"  !! ... and {len(plan.problems) - 15} more")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dest_root", nargs="?", help="root the unit folders are created under")
    ap.add_argument("--db", help="path to file_index.duckdb; defaults to $FIDX_DB, "
                                 "then ./index/file_index.duckdb, then the repo layout")
    ap.add_argument("--unit", action="append", help="only this unit_id (repeatable)")
    ap.add_argument("--path-prefix", help="only files currently under this prefix")
    ap.add_argument("--layout", choices=["preserve", "flat"], default="preserve",
                    help="keep each unit's internal folder structure, or flatten it")
    ap.add_argument("--include-unassigned", action="store_true",
                    help="also move files with no unit (off by default: those are "
                         "the ones you have not decided about)")
    ap.add_argument("--unassigned-folder", default="_unassigned")
    ap.add_argument("--on-collision", choices=["rename", "skip", "fail"], default="rename")
    ap.add_argument("--copy", action="store_true", help="copy instead of move")
    ap.add_argument("--apply", action="store_true", help="actually touch the filesystem")
    ap.add_argument("--manifest", help="where to write the CSV manifest")
    ap.add_argument("--no-reindex", action="store_true",
                    help="leave the index pointing at the old paths")
    ap.add_argument("--prune-empty-dirs", action="store_true",
                    help="remove source directories the move emptied")
    ap.add_argument("--undo", help="reverse a manifest written by an earlier run")
    ap.add_argument("--reindex-only", metavar="MANIFEST",
                    help="do not touch the filesystem; just point the index at the "
                         "paths this manifest says files were moved to. For when "
                         "the move succeeded but the index was locked at the time")
    args = ap.parse_args(argv)

    if args.db:
        db, how = Path(args.db).expanduser(), "--db"
    else:
        db, how = default_db()
    args.db = str(db)

    if args.reindex_only:
        done = [m for m in load_manifest(Path(args.reindex_only))
                if m.status in ("moved", "copied")]
        print(f"index: {db}  [{how}]")
        print(reindex(db, [(m.src, m.dst) for m in done]))
        return 0

    if args.undo:
        return do_undo(args)
    if not args.dest_root:
        ap.error("dest_root is required (or use --undo)")

    if not db.exists():
        print(f"no index at {db} (resolved from {how}).\n"
              "Pass --db explicitly, or set FIDX_DB to the same value the MCP "
              "server is configured with.", file=sys.stderr)
        return 2
    print(f"index: {db}  [{how}]")

    dest = Path(_norm(args.dest_root))
    try:
        con = duckdb.connect(str(db), read_only=True)
    except duckdb.IOException as e:
        # DuckDB on Windows opens the database with no sharing, so a running MCP
        # server blocks not just writes but read-only opens and even a file copy
        # (WinError 32). There is no snapshot trick available: the only way to
        # read this index is to be the process that holds it.
        print(f"index {db} is locked by another process -- the MCP server, most "
              f"likely.\n  {e}\n"
              "Stop the server and re-run. Even the dry run needs to read the "
              "index, and --apply needs write access to reindex afterwards.",
              file=sys.stderr)
        return 2
    plan = build_plan(con, args)
    con.close()

    if not plan.moves:
        print("nothing matched. Check --unit / --path-prefix, or that record_unit "
              "has been called at all.")
        return 1

    # refuse to move a tree into itself unless the user insists via --path-prefix
    for m in plan.moves[:1]:
        if _norm(m.src).lower().startswith(_norm(str(dest)).lower() + "/"):
            print(f"destination {dest} is an ancestor of the files being moved; "
                  "pick a destination outside the indexed tree.", file=sys.stderr)
            return 2

    preflight(plan, args)
    summarise(plan, args)

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    manifest = Path(args.manifest) if args.manifest else Path(f"moves-{stamp}.csv")

    if not args.apply:
        write_manifest(manifest, plan)
        print(f"\nDRY RUN. Plan written to {manifest}")
        print("Read it, then re-run the same command with --apply.")
        return 0

    if any(m.status == "failed" for m in plan.moves) and args.on_collision == "fail":
        write_manifest(manifest, plan)
        print(f"\nAborted on collisions. See {manifest}", file=sys.stderr)
        return 1

    execute(plan, args)
    write_manifest(manifest, plan)

    done = [m for m in plan.moves if m.status in ("moved", "copied")]
    failed = [m for m in plan.moves if m.status == "failed"]
    print(f"\n{len(done)} file(s) {'copied' if args.copy else 'moved'}, "
          f"{len(failed)} failed. Manifest: {manifest}")
    for m in failed[:10]:
        print(f"  !! {m.src}: {m.error}")

    if args.prune_empty_dirs and not args.copy:
        pruned = prune_empty_dirs(plan, args.path_prefix)
        print(f"pruned {len(pruned)} empty source director(ies)")

    if args.no_reindex:
        print("index left untouched (--no-reindex); it now points at paths that "
              "have moved. Re-ingest before using the MCP server again.")
    elif args.copy:
        print("index left untouched: a copy leaves the originals where the index "
              "expects them.")
    else:
        print(reindex(db, [(m.src, m.dst) for m in done]))

    print(f"\nTo reverse this run:  python {Path(__file__).name} --undo {manifest} --apply")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
