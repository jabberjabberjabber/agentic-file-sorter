"""Findability: the expected cost, in bits, of reaching a file by browsing.

A person looking for a file opens folders from the top. At each folder they
pay to open it (ALPHA), to pick the next entry (a glance if there are few, a
scan if there are many), and, where labels don't say what is inside, for the
wrong folders they open and back out of. In the last folder they pay to tell
the file apart from its neighbours: nothing for an informative name, a binary
search through a dated or numbered run, and opening files one by one in a
pile of IMG_4821s.

Each file's efficiency is the cost of reaching it in the best balanced tree
the same files could have (every label fitting, b subfolders a level, leaf
folders of m entries), over its cost in the tree being scored, at most 1.
The score is the weighted mean efficiency, times 100. Weights are uniform per
distinct file (copies are clutter, reached at the cheapest copy), no original
folder may carry more than GROUP_CAP of the total, and _NoBackup weighs less.

Things a person treats as one object -- a git repo, a code project, a saved
web site, a machine-learning dataset -- are one item: reached by opening
them, not judged inside.

The original tree is scored the same way, so "original 31, now 74" is a fair
comparison. Unplaced files are scored where the mirror puts them:
_Unassigned/<their original path>.

Every constant is a guess; tune them here.
"""

from __future__ import annotations

import math
import posixpath
import re
from collections import Counter
from typing import Any, Callable

ALPHA = 2.0        # opening a folder
G0 = 8             # entries taken in at a glance before scanning starts
BETA = 0.5         # each further entry, scanning
NAMED_SKIM = 0.3   # an informatively named file costs this share of an entry to skim past
DELTA = 1.5        # opening one file whose name says nothing
PEEK = 1.0         # looking into a wrong folder before backing out
EVIDENCE_FLOOR = 0.75   # share of label fit kept by a folder nothing in which was inspected
GROUP_CAP = 0.05   # most of the total weight one original folder may carry
NOBACKUP_WEIGHT = 0.25  # installers, caches, junk: rarely looked for

# Bands are on the share of the possible improvement over the original tree
# that has been made: (now - original) / (100 - original). Calibrated on one
# archive (finished runs made 0.14-0.21 of it); expect to move these.
BANDS = [(0.02, "UNACCEPTABLE"), (0.04, "BELOW POOR"), (0.06, "POOR"), (0.8, "ABOVE POOR"), (0.09, "BELOW MEDIOCRE"), (0.09, "MEDIOCRE"), (0.12, "ABOVE MEDIOCRE"), (0.14, "BELOW AVERAGE"), (0.18, "AVERAGE"), (0.20, "ABOVE AVERAGE"), (0.22, "GOOD"), (0.25, "ALMOST GREAT"), (0.30, "GREAT"), (0.40, "EXCELLENT"), (0.50, "S-TIER")]

# ------------------------------------------------------------------ names

_GENERIC_FILE = set("""img image images dsc dscn dscf dcim pxl mvimg vid video mov movie photo
photos picture pic pics scan scanned scans screenshot screen shot capture untitled document doc
docs file files new download downloads copy clip rec recording audio track export output temp
tmp test page frame data final draft unnamed noname default backup bak sample item""".split())
_GENERIC_FOLDER = set("""new folder untitled misc miscellaneous stuff other others temp tmp crap
junk old done folder folders files data test tests copy backup backups unsorted random things
download downloads desktop various more extra archive""".split())
_WORD = re.compile(r"[a-z]{3,}")
_HEXRUN = re.compile(r"[0-9a-f]{10,}")
_DIGITS = re.compile(r"\d+")
_COPYNUM = re.compile(r"\(\d+\)|\bcopy\b| - copy", re.I)
_YEARISH = re.compile(r"(19|20)\d\d")

PROJECT_MARKERS = {"package.json", "requirements.txt", "pyproject.toml", "cargo.toml", "go.mod",
                   "gemfile", "pom.xml", "cmakelists.txt", "setup.py", "build.gradle",
                   "platformio.ini", "west.yml"}
WEB_EXT = {"htm", "html", "php", "asp", "aspx", "shtml"}
WEB_PARTS = {"css", "js", "gif", "jpg", "jpeg", "png", "svg", "ico", "webp"}  # what pages pull in
# A folder named like a web site is a saved copy of one.
_DOMAIN = re.compile(r"^(www\.)?[\w-]+(\.[\w-]+)*\.(com|org|net|edu|gov|mil|io|info|biz|co|us|uk|"
                     r"de|fr|nl|ru|jp|cn|au|ca|eu|tv|me|ly|dev|app)$", re.I)
_SPLITS = {"train", "val", "valid", "validation", "test"}
IMAGE_EXT = {"jpg", "jpeg", "png", "bmp", "tif", "tiff", "webp"}


def stem_ext(name: str) -> tuple[str, str]:
    i = name.rfind(".")
    return (name[:i], name[i + 1:].lower()) if i > 0 else (name, "")


def group_key(name: str) -> str:
    """Digits collapsed, case folded: DSC_0032.JPG and DSC_0107.JPG share one."""
    stem, ext = stem_ext(name)
    return _DIGITS.sub("#", stem.lower()) + "." + ext


def name_is_informative(name: str) -> bool:
    """Does the name say what the file is? IMG_4821, scan0001, document(3),
    a hash: no. 'Linux Quick Reference Guide': yes."""
    stem, _ = stem_ext(name)
    low = _HEXRUN.sub(" ", stem.lower())
    return any(w not in _GENERIC_FILE for w in _WORD.findall(low))


def has_meaningful_sort_key(key: str) -> bool:
    """A run that sorts usefully: dates, versions, sequences. Copy counters
    like 'document(#)' are numbers but not an order anyone browses by."""
    return "#" in key and not _COPYNUM.search(key.replace("(#)", "(1)"))


def label_fit(label: str, parent_label: str) -> float:
    """How well a folder's name predicts what is in it, 0..1, from the name
    alone: 'New folder (2)', 'misc', 'crap' predict nothing; a name repeating
    its parent's adds nothing; a dated name sorts."""
    low = label.lower().strip()
    words = [w for w in _WORD.findall(_HEXRUN.sub(" ", low)) if w not in _GENERIC_FOLDER]
    if low and low == parent_label.lower().strip():
        fit = 0.4
    elif words:
        fit = 0.9
    elif _YEARISH.search(low):
        fit = 0.8
    else:
        fit = 0.3
    if _COPYNUM.search(label):
        fit *= 0.7
    return fit


def find_units(files: list[tuple[str, str, str]], extra: set[str]) -> dict[str, str]:
    """files: (path, parent, name). Returns lowercased file path -> the
    outermost unit root holding it. Units: the server's own (git repos,
    node_modules, saved pages' _files folders), any folder holding a project
    marker, saved web sites (30+ files, mostly pages and what they pull in, or
    a folder named like a domain), and machine-learning datasets (a folder
    holding images/ and labels/, or train/ val/ splits of them)."""
    roots = set(extra)
    here: dict[str, list[int]] = {}            # folder -> [files, pages, page parts]
    pics: dict[str, set[str]] = {}             # folder -> image stems
    notes: dict[str, set[str]] = {}            # folder -> .txt stems
    for path, parent, name in files:
        low = name.lower()
        if low in PROJECT_MARKERS:
            roots.add(parent.lower())
        stem, ext = stem_ext(low)
        c = here.setdefault(parent.lower(), [0, 0, 0])
        c[0] += 1
        c[1] += ext in WEB_EXT
        c[2] += ext in WEB_PARTS
        if ext in IMAGE_EXT:
            pics.setdefault(parent.lower(), set()).add(stem)
        elif ext == "txt":
            notes.setdefault(parent.lower(), set()).add(stem)
    # Images each with a same-named .txt beside them: annotated training data.
    for d, stems in pics.items():
        if len(stems) >= 100 and len(stems & notes.get(d, set())) >= 0.5 * len(stems):
            roots.add(d)
    total: dict[str, list[int]] = {}           # the same, whole subtree
    kids: dict[str, set[str]] = {}
    for d, c in here.items():
        while True:
            t = total.setdefault(d, [0, 0, 0])
            t[0] += c[0]
            t[1] += c[1]
            t[2] += c[2]
            i = d.rfind("/")
            if i <= 2:
                break
            kids.setdefault(d[:i], set()).add(d[i + 1:])
            d = d[:i]
    for d, (n, pages, parts) in total.items():
        site = n >= 30 and pages >= 5 and pages + parts >= 0.8 * n
        sub = kids.get(d, set())
        name = d.rsplit("/", 1)[-1]
        dataset = {"images", "labels"} <= sub or (name in _SPLITS and "images" in sub)
        if site or dataset or _DOMAIN.match(d.rsplit("/", 1)[-1]):
            roots.add(d)
    # A split (train/, val/) of a dataset: the dataset is the folder above,
    # when splits are all it holds.
    for d in list(roots):
        up, _, name = d.rpartition("/")
        if name in _SPLITS and kids.get(up, set()) <= _SPLITS | {"images", "labels", "bad"}:
            roots.add(up)
    out: dict[str, str] = {}
    if not roots:
        return out
    for path, _, _ in files:
        low = path.lower()
        i = low.find("/", 3)
        while i != -1:
            if low[:i] in roots:
                out[low] = path[:i]
                break
            i = low.find("/", i + 1)
    return out


# ------------------------------------------------------------------ trees

class Folder:
    __slots__ = ("path", "name", "subs", "named", "groups", "pile", "files", "seen", "parent")

    def __init__(self, path: str, parent: "Folder | None") -> None:
        self.path, self.parent = path, parent
        self.name = path.rsplit("/", 1)[-1] if path else ""
        self.subs: dict[str, Folder] = {}
        self.named = 0                       # informatively named files
        self.groups: Counter = Counter()     # sortable run -> size
        self.pile = 0                        # files only opening tells apart
        self.files = 0                       # items in the whole subtree
        self.seen = 0                        # of those, inspected


class Tree:
    def __init__(self) -> None:
        self.root = Folder("", None)

    def folder(self, path: str) -> Folder:
        f = self.root
        if not path:
            return f
        acc = ""
        for part in path.split("/"):
            if not part:
                continue
            acc = f"{acc}/{part}" if acc else part
            nxt = f.subs.get(part.lower())
            if nxt is None:
                nxt = f.subs[part.lower()] = Folder(acc, f)
            f = nxt
        return f

    def walk(self):
        stack = [self.root]
        while stack:
            f = stack.pop()
            yield f
            stack.extend(f.subs.values())


def entries(f: Folder) -> float:
    """What a person has to take in at this folder, in entry-equivalents."""
    return len(f.subs) + len(f.groups) + (1 if f.pile else 0) + NAMED_SKIM * f.named


def glance(g: float) -> float:
    if g <= 1:
        return 0.0
    if g <= G0:
        return math.log2(g)
    return math.log2(G0) + BETA * (g - G0)


NAMED, RUN, PILE, UNIT = 0, 1, 2, 3


def within(kind: int, f: Folder, key: str) -> float:
    if kind == RUN:
        n = f.groups[key]
        return math.log2(n) if n > 1 else 0.0
    if kind == PILE:
        return DELTA * f.pile / 2 if f.pile > 1 else 0.0
    return 0.0


def fits(tree: Tree) -> dict[int, float]:
    out: dict[int, float] = {}
    for f in tree.walk():
        if f.parent is None:
            continue
        ev = min(1.0, f.seen / min(30.0, math.sqrt(f.files))) if f.files else 1.0
        out[id(f)] = label_fit(f.name, f.parent.name) * (EVIDENCE_FLOOR + (1 - EVIDENCE_FLOOR) * ev)
    return out


class PathCost:
    """Open the root, choose down to a folder (paying for wrong folders where
    labels mislead), open it."""

    def __init__(self, fit: dict[int, float]) -> None:
        self.fit = fit
        self.cache: dict[int, float] = {}
        self.e: dict[int, float] = {}

    def entries(self, f: Folder) -> float:
        v = self.e.get(id(f))
        if v is None:
            v = self.e[id(f)] = entries(f)
        return v

    def __call__(self, f: Folder) -> float:
        chain = []
        g = f
        while g is not None and id(g) not in self.cache:
            chain.append(g)
            g = g.parent
        for g in reversed(chain):
            if g.parent is None:
                self.cache[id(g)] = ALPHA
                continue
            p = g.parent
            n = len(p.subs)
            detour = (1 - self.fit.get(id(g), 0.5)) * (n - 1) / 2 * (ALPHA + PEEK) if n > 1 else 0.0
            self.cache[id(g)] = self.cache[id(p)] + glance(self.entries(p)) + detour + ALPHA
        return self.cache[id(f)]


def optimal(n_entries: int, named_share: float) -> float:
    """Per-item cost of the best balanced tree with fully fitting labels:
    folders of b subfolders down to leaf folders of m entries."""
    if n_entries <= 1:
        return ALPHA
    best = math.inf
    leaf_weight = named_share * NAMED_SKIM + (1 - named_share)
    for b in range(2, 51):
        level = ALPHA + glance(b)
        for m in (1, 2, 3, 4, 6, 8, 12, 16, 24, 32, 48, 64, 96, 128, 192, 256):
            if m > n_entries:
                break
            depth = math.log(n_entries / m) / math.log(b)
            best = min(best, depth * level + ALPHA + glance(m * leaf_weight))
    return best


def capped_shares(raw: list[float]) -> list[float]:
    """Group shares from raw group weights, none above GROUP_CAP: cap, hand
    the excess to the rest, repeat until nothing is over."""
    total = sum(raw) or 1.0
    share = [v / total for v in raw]
    cap = max(GROUP_CAP, 1.0 / len(raw)) if raw else 1.0
    fixed = [False] * len(raw)
    for _ in range(50):
        over = [i for i, s in enumerate(share) if not fixed[i] and s > cap + 1e-12]
        if not over:
            break
        for i in over:
            fixed[i] = True
        left = 1.0 - cap * sum(fixed)
        rest = sum(v for v, fx in zip(raw, fixed) if not fx) or 1.0
        share = [cap if fx else left * v / rest for v, fx in zip(raw, fixed)]
    return share


def _under(path: str, top: str) -> bool:
    p, t = path.lower(), top.lower().strip("/")
    return p == t or p.startswith(t + "/")


# ------------------------------------------------------------------ score

class Scorer:
    """What doesn't change while the agent works, worked out once: each file's
    kind of name, the unit holding it, which files are copies of one another,
    the yardstick. Scoring a placement is then a light pass."""

    def __init__(self, files: list[tuple[str, str, str, int]], extra_units: set[str]) -> None:
        # files: (path, parent, name, size), in the order later calls give rules and seen
        self.n = len(files)
        self.path = [f[0] for f in files]
        self.parent = [f[1] for f in files]
        units = find_units([(p, d, n) for p, d, n, _ in files], extra_units)
        self.unit = [units.get(p.lower()) for p in self.path]
        self.kind: list[int] = []
        self.key: list[str] = []
        self.target: list[int] = []
        target_of: dict[tuple, int] = {}
        group_of: dict[str, int] = {}
        self.tgroup: list[int] = []          # per target: its weight group
        t_run: list[str] = []                # per target: its run or pile key, if any
        n_named = n_units = 0
        for (path, parent, name, size), u in zip(files, self.unit):
            if u:
                kind, key, tk = UNIT, "", ("\x00unit", u.lower())
            else:
                key = group_key(name)
                kind = NAMED if name_is_informative(name) else RUN if has_meaningful_sort_key(key) else PILE
                tk = (name.lower(), size)
            self.kind.append(kind)
            self.key.append(key)
            t = target_of.get(tk)
            if t is None:
                t = target_of[tk] = len(self.tgroup)
                self.tgroup.append(group_of.setdefault((u or parent).lower(), len(group_of)))
                t_run.append(key if kind in (RUN, PILE) else "")
                n_named += kind == NAMED
                n_units += kind == UNIT
            self.target.append(t)
        self.n_targets = len(self.tgroup)
        self.n_groups = len(group_of)
        # The yardstick: a perfect tree holds each named file, each run, each pile, each unit.
        run_size = Counter((g, k) for g, k in zip(self.tgroup, t_run) if k)
        n_entries = n_named + n_units + len(run_size)
        self.floor = optimal(n_entries, n_named / n_entries if n_entries else 1.0)
        self.best: list[float] = []
        for g, k in zip(self.tgroup, t_run):
            b = self.floor
            n = run_size[(g, k)] if k else 0
            if n > 1:   # telling files apart inside a run or pile: no tree removes it
                b += math.log2(n) if has_meaningful_sort_key(k) else DELTA * n / 2
            self.best.append(b)

    def score(self, rule: list, seen: list[int], place: Callable[[str, Any, str], str],
              nobackup: str | None) -> dict[str, Any]:
        """rule[i] and seen[i] per file; place(parent, rule, path) is the
        folder a file lands in. Files are placed per (parent, rule); a unit
        where its first file goes."""
        tree = Tree()
        where: dict[tuple, Folder] = {}
        unit_at: dict[str, Folder] = {}
        leaf: list[Folder] = []
        files_in: Counter = Counter()
        seen_in: Counter = Counter()
        for i in range(self.n):
            u = self.unit[i]
            if u:
                f = unit_at.get(u)
                if f is None:
                    placed = place(self.parent[i], rule[i], self.path[i])
                    inner = posixpath.dirname(self.path[i][len(u) + 1:])
                    if inner and placed.lower().endswith(inner.lower()):
                        placed = placed[:len(placed) - len(inner)].rstrip("/")
                    f = unit_at[u] = tree.folder(placed)   # the unit's own folder
            else:
                k = (self.parent[i], rule[i])
                f = where.get(k)
                if f is None:
                    f = where[k] = tree.folder(place(self.parent[i], rule[i], self.path[i]))
                kind = self.kind[i]
                if kind == NAMED:
                    f.named += 1
                elif kind == RUN:
                    f.groups[self.key[i]] += 1
                else:
                    f.pile += 1
            leaf.append(f)
            files_in[id(f)] += 1
            seen_in[id(f)] += seen[i]
        for f in reversed(list(tree.walk())):        # subtree counts, deepest first
            f.files += files_in[id(f)]
            f.seen += seen_in[id(f)]
            if f.parent is not None:
                f.parent.files += f.files
                f.parent.seen += f.seen
        fit = fits(tree)
        cost_to = PathCost(fit)

        tcost = [math.inf] * self.n_targets
        tleaf: list[Folder | None] = [None] * self.n_targets
        textra = [1.0] * self.n_targets
        nob: dict[int, bool] = {}
        item: dict[tuple, float] = {}
        for i in range(self.n):
            f = leaf[i]
            kind = self.kind[i]
            ck = (id(f), kind, self.key[i])
            c = item.get(ck)
            if c is None:
                c = item[ck] = cost_to(f) if kind == UNIT else \
                    cost_to(f) + glance(cost_to.entries(f)) + within(kind, f, self.key[i])
            t = self.target[i]
            if c < tcost[t]:
                tcost[t] = c
                tleaf[t] = f.parent if kind == UNIT and f.parent is not None else f
            if nobackup:
                b = nob.get(id(f))
                if b is None:
                    b = nob[id(f)] = _under(f.path, nobackup)
                if b:
                    textra[t] = NOBACKUP_WEIGHT
        graw = [0.0] * self.n_groups
        for t in range(self.n_targets):
            graw[self.tgroup[t]] += textra[t]
        gshare = capped_shares(graw)
        eff, mean, lost = 0.0, 0.0, Counter()
        for t in range(self.n_targets):
            g = self.tgroup[t]
            w = gshare[g] * textra[t] / graw[g] if graw[g] else 0.0
            c = tcost[t]
            e = min(1.0, self.best[t] / c) if c else 1.0
            eff += w * e
            mean += w * c
            lost[tleaf[t].path] += w * (1 - e)
        return {"score": 100.0 * eff, "mean_bits": mean, "floor_bits": self.floor,
                "targets": self.n_targets, "tree": tree, "fit": fit, "lost": lost}


def band(now: float, original: float) -> str:
    gain = (now - original) / max(1.0, 100.0 - original)
    return next((word for cut, word in BANDS if gain < cut), "GOOD")


def weakest(result: dict[str, Any], n: int = 3, made: set[str] | None = None) -> list[str]:
    """The folders where most of the lost score ends, and why. made: the
    folders the rules created (lowercased); anything deeper was carried over
    from the original as it was."""
    tree: Tree = result["tree"]
    fit = result["fit"]
    by_path = {f.path.lower(): f for f in tree.walk()}
    out = []
    for path, x in result["lost"].most_common(n):
        f = by_path.get(path.lower())
        if f is None or x <= 0:
            continue
        why = []
        if entries(f) > 2 * G0:
            why.append(f"{len(f.subs)} subfolders, {f.named} named files and "
                       f"{len(f.groups)} numbered runs in one place")
        if f.pile > 1:
            why.append(f"{f.pile} files whose names don't say what they are")
        vague, g = [], f
        while g is not None and g.parent is not None:
            if fit.get(id(g), 1.0) < 0.5:
                vague.append(g.name)
            g = g.parent
        if vague:
            why.append("vague folder names on the way: " + ", ".join(reversed(vague)))
        depth = path.count("/") + 1 if path else 0
        if depth > 6:
            why.append(f"{depth} levels deep")
        if f.files and f.seen == 0:
            why.append("nothing in it was inspected")
        if made is not None and path and path.lower() not in made and \
                not path.lower().startswith("_unassigned"):
            why.append("its layout was carried over from the original as it was")
        out.append(f"{path or '(top)'}: {f.files:,} files; {x * 100:.1f} points lost; "
                   + ("; ".join(why) or "crowded on the way down"))
    return out
