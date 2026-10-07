#!/usr/bin/env python
"""Copy an indexed tree into the organized layout the index decided on.

The source is never modified: every file is copied, never moved, so the
organized mirror can be checked side by side with the original and simply
deleted if it is wrong.

    python scripts/build_mirror.py path/to/folder            # dry run
    python scripts/build_mirror.py path/to/folder --apply    # copy

The mirror defaults to a sibling folder, <source>.Organized. Where each file goes
comes from the index's plan, which this script gets by running the server's
export command (`agentic-file-sorter export`, through uv) -- or pass --plan with a
CSV exported earlier. The plan's columns are path, size, new_path, rule.

Safety rules:
  * nothing is copied without --apply; the dry run prints the plan's shape,
    every problem it found, and the disk space needed
  * nothing is ever overwritten: a destination that already holds the same
    file (same size and mtime) is skipped, so an interrupted run can simply be
    started again; any other clash gets a " (2)" style suffix
  * each copy goes to a .partial file first and is renamed when complete, so
    an interruption never leaves a truncated file that looks finished
  * every file's outcome goes into a manifest CSV next to the mirror
  * files the index left unassigned are copied to _Unassigned/<original path>,
    so nothing is silently left behind
  * a file already in the mirror that the plan no longer places there is
    reported as stale, and only deleted if you pass --prune

Standard library only. Python 3.10+.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

REPO = Path(__file__).resolve().parents[1]
UNASSIGNED_DIR = "_Unassigned"
PARTIAL_SUFFIX = ".partial"
# Characters Windows forbids in file and folder names.
INVALID_NAME_CHARS = set('<>:"|?*') | {chr(c) for c in range(32)}


@dataclass
class Copy:
    src: Path
    rel_dest: str  # Destination relative to the mirror root, '/'-separated.
    size: int
    rule: str
    dest: Path | None = None
    status: str = "planned"  # planned | copied | skipped | failed | missing
    note: str = ""


# ------------------------------------------------------------------ paths


def long_path(path: Path) -> str:
    r"""Windows paths past 260 characters need the \\?\ prefix; deep archives hit it."""
    text = str(path.resolve())
    if os.name != "nt" or text.startswith("\\\\?\\"):
        return text
    if text.startswith("\\\\"):  # UNC share
        return "\\\\?\\UNC\\" + text[2:]
    return "\\\\?\\" + text


def same_or_inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def check_relative(rel: str) -> str | None:
    """Why a plan destination is unusable, or None if it is fine."""
    if not rel or rel.startswith("!UNKNOWN/"):
        return "destination uses an unknown shortcut"
    parts = rel.split("/")
    if PureWindowsPath(rel).is_absolute() or rel.startswith("/") or ":" in parts[0]:
        return "destination is absolute"
    for part in parts:
        if part in ("", ".", ".."):
            return f"destination has an empty or relative segment: {rel!r}"
        if set(part) & INVALID_NAME_CHARS or part.endswith((" ", ".")):
            return f"destination name is not valid on Windows: {part!r}"
    return None


def with_suffix_number(rel: str, n: int) -> str:
    folder, _, name = rel.rpartition("/")
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem:
        stem, ext = name, ""
    new = f"{stem} ({n}).{ext}" if ext else f"{stem} ({n})"
    return f"{folder}/{new}" if folder else new


# ------------------------------------------------------------------ plan


def export_plan(source: Path) -> Path:
    """Ask the server to write the plan. Needs uv and the server's environment."""
    out = Path(tempfile.gettempdir()) / f"file-sorter-plan-{time.strftime('%Y%m%d-%H%M%S')}.csv"
    cmd = ["uv", "run", "--project", str(REPO), "agentic-file-sorter", "export", str(out)]
    print(f"Exporting the plan from {source / 'index'} ...")
    result = subprocess.run(cmd, cwd=source, capture_output=True, text=True,
                            encoding="utf-8", errors="replace")
    if result.returncode != 0 or not out.exists():
        detail = (result.stderr or result.stdout).strip()[-1500:]
        hint = ""
        if "lock" in detail.lower() or "being used" in detail.lower():
            hint = ("\nThe index is open in a running agent. Quit the agent (or stop its "
                    "file-sorter server), then run this again.")
        sys.exit(f"Export failed (exit {result.returncode}):\n{detail}{hint}")
    return out


def read_plan(plan: Path, source: Path) -> tuple[list[Copy], list[str]]:
    copies: list[Copy] = []
    problems: list[str] = []
    with plan.open(encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        missing = {"path", "size", "new_path"} - set(reader.fieldnames or [])
        if missing:
            sys.exit(f"{plan} is not an index plan: missing columns {', '.join(sorted(missing))}")
        for row in reader:
            src = Path(row["path"])
            if not same_or_inside(src, source):
                problems.append(f"outside the source, not copied: {src}")
                continue
            try:
                size = int(float(row["size"] or 0))
            except ValueError:
                size = 0
            rel = (row["new_path"] or "").strip().replace("\\", "/").strip("/")
            if not rel:
                rel = UNASSIGNED_DIR + "/" + src.resolve().relative_to(source.resolve()).as_posix()
            reason = check_relative(rel)
            if reason:
                problems.append(f"{reason}; sent to {UNASSIGNED_DIR}: {src}")
                rel = UNASSIGNED_DIR + "/" + src.resolve().relative_to(source.resolve()).as_posix()
            copies.append(Copy(src, rel, size, row.get("rule") or ""))
    return copies, problems


def resolve_clashes(copies: list[Copy]) -> int:
    """Give every copy a distinct destination. Windows names are case-insensitive."""
    taken: set[str] = set()
    renamed = 0
    for c in sorted(copies, key=lambda c: (c.rel_dest.lower(), str(c.src).lower())):
        rel, n = c.rel_dest, 1
        while rel.lower() in taken:
            n += 1
            rel = with_suffix_number(c.rel_dest, n)
        if n > 1:
            c.note = f"name clash in the plan; renamed from {c.rel_dest.rsplit('/', 1)[-1]}"
            c.rel_dest = rel
            renamed += 1
        taken.add(rel.lower())
    return renamed


# ------------------------------------------------------------------ copy


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(long_path(path), "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def already_copied(src_stat: os.stat_result, dest: Path) -> bool:
    try:
        d = os.stat(long_path(dest))
    except FileNotFoundError:
        return False
    return d.st_size == src_stat.st_size and abs(d.st_mtime - src_stat.st_mtime) < 2


def copy_one(c: Copy, mirror: Path, verify: bool) -> None:
    try:
        src_stat = os.stat(long_path(c.src))
    except FileNotFoundError:
        c.status, c.note = "missing", "source file no longer exists"
        return
    rel, n = c.rel_dest, 1
    while True:
        dest = mirror / rel
        if already_copied(src_stat, dest):
            c.dest, c.status = dest, "skipped"
            c.note = c.note or "already in the mirror"
            return
        if not os.path.exists(long_path(dest)):
            break
        n += 1  # Something else is there: never overwrite it.
        rel = with_suffix_number(c.rel_dest, n)
        c.note = "destination held a different file; renamed"
    c.dest = dest
    os.makedirs(long_path(dest.parent), exist_ok=True)
    partial = dest.with_name(dest.name + PARTIAL_SUFFIX)
    try:
        shutil.copy2(long_path(c.src), long_path(partial))
        copied = os.stat(long_path(partial))
        if copied.st_size != src_stat.st_size:
            raise OSError(f"size mismatch after copy: {copied.st_size} != {src_stat.st_size}")
        if verify and sha256(c.src) != sha256(partial):
            raise OSError("checksum mismatch after copy")
        os.replace(long_path(partial), long_path(dest))
        c.status = "copied"
    except OSError as exc:
        c.status, c.note = "failed", f"{type(exc).__name__}: {exc}"
        try:
            os.remove(long_path(partial))
        except OSError:
            pass


def find_stale(mirror: Path, copies: list[Copy]) -> list[Path]:
    """Files in the mirror that this plan does not put there.

    They are left over from an earlier run whose plan has since changed. Keeping
    them would leave one file filed in two places, which is exactly the mess the
    index is meant to remove -- but deleting is the user's call, not the script's."""
    if not mirror.is_dir():
        return []
    planned = {(mirror / c.rel_dest).resolve() for c in copies}
    stale = []
    for path in mirror.rglob("*"):
        if path.is_file() and path.resolve() not in planned:
            stale.append(path)
    return stale


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:,.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return str(n)


# ------------------------------------------------------------------ main


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Copy an indexed tree into the organized mirror the index planned.")
    parser.add_argument("source", type=Path, help="The indexed folder (holds index/file_index.duckdb)")
    parser.add_argument("--dest", type=Path,
                        help="Mirror folder (default: <source>.Organized next to the source)")
    parser.add_argument("--plan", type=Path, help="A plan CSV from `agentic-file-sorter export`; "
                                                  "exported automatically if omitted")
    parser.add_argument("--apply", action="store_true", help="Copy. Without this, only report.")
    parser.add_argument("--verify", action="store_true",
                        help="Compare SHA-256 of every copy with its source (slower)")
    parser.add_argument("--prune", action="store_true",
                        help="With --apply, delete mirror files this plan no longer places "
                             "(left over from an earlier run). Reported either way.")
    args = parser.parse_args()

    source = args.source.resolve()
    if not source.is_dir():
        sys.exit(f"Not a folder: {source}")
    mirror = (args.dest or source.with_name(source.name + ".Organized")).resolve()
    if same_or_inside(mirror, source):
        sys.exit(f"The mirror must be outside the source tree: {mirror}")

    plan = args.plan.resolve() if args.plan else export_plan(source)
    copies, problems = read_plan(plan, source)
    renamed = resolve_clashes(copies)
    total = sum(c.size for c in copies)

    by_top: dict[str, list[int]] = {}
    for c in copies:
        top = c.rel_dest.split("/", 1)[0]
        stats = by_top.setdefault(top, [0, 0])
        stats[0] += 1
        stats[1] += c.size
    print(f"\nPlan: {plan}")
    print(f"Source: {source}\nMirror: {mirror}\n")
    print(f"{len(copies):,} files, {human(total)}:")
    for top, (n, size) in sorted(by_top.items(), key=lambda kv: -kv[1][1]):
        print(f"  {top:<32} {n:>8,} files  {human(size):>12}")
    unassigned = by_top.get(UNASSIGNED_DIR, [0])[0]
    if unassigned:
        print(f"\n{unassigned:,} files are unassigned in the index; they go to {UNASSIGNED_DIR}/.")
    if renamed:
        print(f"{renamed:,} files share a destination name with another; they get a (2), (3)... suffix.")
    for problem in problems[:20]:
        print(f"  ! {problem}")
    if len(problems) > 20:
        print(f"  ! ... and {len(problems) - 20} more")

    stale = find_stale(mirror, copies)
    if stale:
        action = "will be deleted (--prune)" if args.prune else "left in place; pass --prune to delete"
        print(f"\n{len(stale):,} files in the mirror are not in this plan, {action}:")
        for path in stale[:10]:
            print(f"  - {path.relative_to(mirror).as_posix()}")
        if len(stale) > 10:
            print(f"  - ... and {len(stale) - 10} more")

    probe = mirror if mirror.exists() else mirror.parent
    free = shutil.disk_usage(probe).free
    print(f"\nFree space on the mirror's drive: {human(free)}; needed at most: {human(total)}")
    if total > free:
        sys.exit("Not enough free space. Nothing was copied.")

    if not args.apply:
        print("\nDry run: nothing was copied. Run again with --apply to build the mirror.")
        return

    mirror.mkdir(parents=True, exist_ok=True)
    manifest = mirror.with_name(f"{mirror.name}.manifest-{time.strftime('%Y%m%d-%H%M%S')}.csv")
    started, done_bytes, last = time.monotonic(), 0, 0.0
    try:
        for i, c in enumerate(copies, 1):
            copy_one(c, mirror, args.verify)
            done_bytes += c.size
            now = time.monotonic()
            if now - last > 2 or i == len(copies):
                pct = 100 * done_bytes / total if total else 100
                print(f"\r  {i:,}/{len(copies):,} files, {human(done_bytes)} ({pct:.0f}%)",
                      end="", flush=True)
                last = now
    except KeyboardInterrupt:
        print("\nStopped. Run the same command again to continue where it left off.")
    finally:
        print()
        with manifest.open("w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(["source", "destination", "size", "rule", "status", "note"])
            for c in copies:
                writer.writerow([c.src, c.dest or "", c.size, c.rule, c.status, c.note])

    pruned = 0
    if args.prune:
        for path in stale:
            try:
                os.remove(long_path(path))
                pruned += 1
            except OSError as exc:
                print(f"  ! cannot delete {path}: {exc}")
        for folder in sorted((p for p in mirror.rglob("*") if p.is_dir()),
                             key=lambda p: -len(p.parts)):
            try:
                folder.rmdir()  # Only succeeds when empty.
            except OSError:
                pass

    counts: dict[str, int] = {}
    for c in copies:
        counts[c.status] = counts.get(c.status, 0) + 1
    if pruned:
        counts["pruned"] = pruned
    elapsed = time.monotonic() - started
    print(", ".join(f"{n:,} {status}" for status, n in sorted(counts.items()))
          + f" in {elapsed:,.0f} s.")
    print(f"Manifest: {manifest}")
    failed = [c for c in copies if c.status in ("failed", "missing")]
    for c in failed[:20]:
        print(f"  ! {c.status}: {c.src} -- {c.note}")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
