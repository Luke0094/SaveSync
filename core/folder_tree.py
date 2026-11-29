"""
SaveSync - The Library's folders, kept the same on every PC.

The folders of the Library's sidebar (config "library_folders": [{name, color, children: [...]}]) are collections the
player builds by hand, and a game is in one by its path ("RPG/JRPG", GameEntry.category - or a Not installed game's
card, core.archive_games). Built on one PC they should not have to be built again on the other, so the whole
structure travels with the configuration (core.config_sync): new folders and subfolders, renames, moves, colours and
deletions.

Two PCs can change the same folder while apart, so each folder carries what it takes to be merged without asking:

- ``id``: who it is, whatever its name or place. A folder made before ids were kept gets one from its path
  ("p:rpg/jrpg"), the same on every PC - so two PCs that both have "RPG" agree it is one folder.
- ``mtime``: when its name, colour or place last changed (0 for one never changed since ids were kept). The most
  recent change of a folder wins.
- a deletion leaves a mark (config "library_folders_deleted": {id: when}) that travels too: the folder goes on the
  other PC as well - its games come out of it, nothing else - unless it was changed there after.

The marks are what a merge needs, and only that: stamp() makes them from what the sidebar changed (every edit of the
folders goes through save_folders), merge() joins two PCs' trees, apply_remote() makes a merge this PC's, moving its
games - installed or not - along with their folders.
"""
import copy
import logging
import time
import uuid

logger = logging.getLogger(__name__)

FOLDERS_KEY = "library_folders"
DELETED_KEY = "library_folders_deleted"
_KEEP_MARKS_S = 400 * 86400          # a deletion is remembered for over a year: long enough for any PC to hear of it


def _legacy_id(path: str) -> str:
    return "p:" + path.casefold()


def _now() -> float:
    return time.time()


# ── flat form: {id: {name, color, parent, mtime}} + the order of each parent's children ─────────────────────────────

def _flatten(tree: list, parent: str = "", prefix: str = "", out=None, order=None) -> tuple:
    """(nodes, order): every folder of *tree* by id - its own fields, its parent's id ("" at the root) - and, per
    parent, its children's ids in order. Folders without an id get their path's (see _legacy_id)."""
    if out is None:
        out, order = {}, {}
    for f in tree or []:
        if not isinstance(f, dict) or not str(f.get("name", "") or "").strip():
            continue
        name = str(f["name"])
        path = f"{prefix}/{name}" if prefix else name
        fid = str(f.get("id") or _legacy_id(path))
        if fid in out:                       # (the same id twice - a copy: the first one counts)
            continue
        extra = {k: copy.deepcopy(v) for k, v in f.items() if k not in ("name", "color", "children", "id", "mtime")}
        out[fid] = {"name": name, "color": f.get("color") or "", "parent": parent,
                    "mtime": float(f.get("mtime") or 0), "extra": extra}
        order.setdefault(parent, []).append(fid)
        _flatten(f.get("children") or [], fid, path, out, order)
    return out, order


def _paths(nodes: dict) -> dict:
    """{id: its path} (for a tree without cycles)."""
    cache: dict = {}

    def path_of(fid, seen=()):
        if fid in cache:
            return cache[fid]
        n = nodes[fid]
        p = n["parent"]
        if p and p in nodes and p not in seen:
            out = f"{path_of(p, seen + (fid,))}/{n['name']}"
        else:
            out = n["name"]
        cache[fid] = out
        return out

    return {fid: path_of(fid) for fid in nodes}


def _build(nodes: dict, order: dict) -> list:
    """The nested tree back from the flat form, children in *order*."""
    def children(parent):
        out = []
        for fid in order.get(parent, []):
            n = nodes[fid]
            node = {"name": n["name"], "color": n["color"], "id": fid, "mtime": n["mtime"]}
            node.update(n.get("extra") or {})
            node["children"] = children(fid)
            out.append(node)
        return out
    return children("")


# ── what this PC changed: stamp ──────────────────────────────────────────────────────────────────────────────────────

def stamp(old_tree: list, new_tree: list, marks: dict) -> tuple:
    """(new tree, marks): *new_tree* - the sidebar's edit of *old_tree* - with every folder given an id, and the
    time of now on each folder whose name, colour or place the edit changed (a new one too); a folder the edit took
    away gets a deletion mark. Nothing else changes."""
    old, _ = _flatten(old_tree)
    new_tree = copy.deepcopy(new_tree or [])
    used: set = set()

    def collect(tree):
        for f in tree:
            if isinstance(f, dict):
                if f.get("id"):
                    used.add(str(f["id"]))
                collect(f.get("children") or [])

    def assign(tree, prefix=""):
        # A folder with no id yet: one that was there before ids were kept takes its path's (the id every PC gives
        # it); a new one a fresh id - never its path's, which a folder renamed away from that path may still hold.
        for f in tree:
            if not isinstance(f, dict) or not str(f.get("name", "") or "").strip():
                continue
            path = f"{prefix}/{f['name']}" if prefix else str(f["name"])
            if not f.get("id"):
                cand = _legacy_id(path)
                f["id"] = cand if (cand in old and cand not in used) else uuid.uuid4().hex
                used.add(f["id"])
            assign(f.get("children") or [], path)

    collect(new_tree)
    assign(new_tree)
    new, order = _flatten(new_tree)
    now = _now()
    for fid, n in new.items():
        before = old.get(fid)
        if before is None or (before["name"], before["color"], before["parent"]) != (n["name"], n["color"], n["parent"]):
            n["mtime"] = now
        else:
            n["mtime"] = before["mtime"]
    marks = dict(marks or {})
    for fid in old:
        if fid not in new:
            marks[fid] = now
    for fid in new:
        marks.pop(fid, None)                 # (made again after it was deleted)
    return _build(new, order), _prune(marks, now)


def _prune(marks: dict, now: float) -> dict:
    return {k: float(v) for k, v in (marks or {}).items() if now - float(v or 0) < _KEEP_MARKS_S}


# ── two PCs' trees: merge ────────────────────────────────────────────────────────────────────────────────────────────

def merge(local_tree: list, local_marks: dict, remote_tree: list, remote_marks: dict) -> tuple:
    """(tree, marks): the two PCs' folders as one. Per folder (by id) the most recent change wins - name, colour and
    place together; a tie keeps this PC's. A folder deleted on either PC after its last change is gone; its
    children that were not deleted with it go to the root. Two folders of one parent with one name are one (the
    smaller id stays: both PCs pick the same). This PC's order is kept; what only the other PC has comes after."""
    loc, loc_order = _flatten(local_tree)
    rem, rem_order = _flatten(remote_tree)
    marks = {}
    for src in (local_marks or {}, remote_marks or {}):
        for k, v in src.items():
            marks[k] = max(float(v or 0), marks.get(k, 0.0))

    nodes: dict = {}
    for fid in list(loc) + [f for f in rem if f not in loc]:
        a, b = loc.get(fid), rem.get(fid)
        n = copy.deepcopy(a if b is None or (a is not None and a["mtime"] >= b["mtime"]) else b)
        if fid in marks and marks[fid] >= n["mtime"]:
            continue                         # deleted after its last change
        nodes[fid] = n
    for fid in nodes:
        marks.pop(fid, None)                 # (changed after a deletion: it stays, and the mark goes)

    # a parent that is gone: to the root
    for n in nodes.values():
        if n["parent"] and n["parent"] not in nodes:
            n["parent"] = ""
    # a cycle (one PC moved A under B, the other B under A): the folder changed longest ago goes to the root
    for fid in list(nodes):
        seen, cur = [], fid
        while cur and cur not in seen:
            seen.append(cur)
            cur = nodes[cur]["parent"]
        if cur:                              # back on a folder already walked: a cycle
            loop = seen[seen.index(cur):]
            oldest = min(loop, key=lambda x: (nodes[x]["mtime"], x))
            nodes[oldest]["parent"] = ""

    # one parent, one name: one folder
    while True:
        by_key: dict = {}
        dup = None
        for fid in sorted(nodes):
            key = (nodes[fid]["parent"], nodes[fid]["name"].casefold())
            if key in by_key:
                dup = (by_key[key], fid)
                break
            by_key[key] = fid
        if dup is None:
            break
        keep, drop = dup                      # (sorted: keep is the smaller id)
        if nodes[drop]["mtime"] > nodes[keep]["mtime"]:
            nodes[keep].update({k: nodes[drop][k] for k in ("name", "color", "mtime", "extra")})
        for n in nodes.values():
            if n["parent"] == drop:
                n["parent"] = keep
        del nodes[drop]

    # order: this PC's, then the other PC's for what this one did not have where it is now
    order: dict = {}
    placed = set()
    for src_order in (loc_order, rem_order):
        for parent, kids in src_order.items():
            for fid in kids:
                if fid in nodes and fid not in placed and nodes[fid]["parent"] == parent:
                    order.setdefault(parent, []).append(fid)
                    placed.add(fid)
    for fid, n in nodes.items():             # (moved somewhere neither PC listed it: at the end there)
        if fid not in placed:
            order.setdefault(n["parent"], []).append(fid)
    return _build(nodes, order), _prune(marks, _now())


def _canon(tree: list, marks: dict) -> tuple:
    nodes, order = _flatten(tree)
    return (sorted((k, v["name"], v["color"], v["parent"], v["mtime"]) for k, v in nodes.items()),
            sorted(order.items()), sorted((k, round(float(v), 3)) for k, v in (marks or {}).items()))


def category_map(old_tree: list, new_tree: list):
    """A function: a game's folder path under *old_tree* -> its path under *new_tree* (the folder renamed or moved:
    the new path; deleted: ""; a path no folder of *old_tree* holds: unchanged). The deepest folder that holds the
    path decides, so a subfolder that moved on its own follows its own move."""
    old_nodes, _ = _flatten(old_tree)
    new_nodes, _ = _flatten(new_tree)
    old_paths, new_paths = _paths(old_nodes), _paths(new_nodes)
    by_depth = sorted(old_paths.items(), key=lambda kv: -len(kv[1]))

    def remap(cat: str) -> str:
        cat = cat or ""
        if not cat:
            return cat
        for fid, p in by_depth:
            if cat == p or cat.startswith(p + "/"):
                new = new_paths.get(fid)
                return (new + cat[len(p):]) if new is not None else ""
        return cat
    return remap


# ── on this PC ───────────────────────────────────────────────────────────────────────────────────────────────────────

def ensure_ids() -> bool:
    """Give the folders made before ids were kept their id - from their path as it is NOW, mtime 0, no mark - before
    any of them can be edited. Left to the first edit, a rename or a move would have given the folder the id of its
    NEW path: taken for a new folder, with the old one deleted, the other PC would have emptied it instead of
    following it. True when the configuration was written."""
    from core.config_manager import get_config
    cfg = get_config()
    tree = cfg.get(FOLDERS_KEY, []) or []

    def lacks(t):
        return any(isinstance(f, dict) and (not f.get("id") or lacks(f.get("children") or [])) for f in t)

    if not lacks(tree):
        return False
    nodes, order = _flatten(tree)
    cfg.set(FOLDERS_KEY, _build(nodes, order))
    return True


def save_folders(new_tree: list) -> None:
    """The sidebar's edit of the folders, written: stamped against what was there (see stamp)."""
    from core.config_manager import get_config
    cfg = get_config()
    tree, marks = stamp(cfg.get(FOLDERS_KEY, []) or [], new_tree, cfg.get(DELETED_KEY, {}) or {})
    cfg.set(FOLDERS_KEY, tree)
    cfg.set(DELETED_KEY, marks)


def remote_changes(remote_tree, remote_marks) -> bool:
    """Would the other PC's folders change this PC's?"""
    from core.config_manager import get_config
    cfg = get_config()
    local_tree, local_marks = cfg.get(FOLDERS_KEY, []) or [], cfg.get(DELETED_KEY, {}) or {}
    if not remote_tree and not remote_marks:
        return False
    tree, marks = merge(local_tree, local_marks, remote_tree or [], remote_marks or {})
    return _canon(tree, marks) != _canon(local_tree, local_marks)


def apply_remote(remote_tree, remote_marks) -> bool:
    """Make the other PC's folders this PC's too (see merge), and move the games along: a library game's folder
    (GameEntry.category) and a Not installed game's (its card, core.archive_games) follow a rename or a move, and
    come out of a folder that was deleted. True when anything changed."""
    from core.config_manager import get_config
    cfg = get_config()
    local_tree, local_marks = cfg.get(FOLDERS_KEY, []) or [], cfg.get(DELETED_KEY, {}) or {}
    if not remote_tree and not remote_marks:
        return False
    tree, marks = merge(local_tree, local_marks, remote_tree or [], remote_marks or {})
    if _canon(tree, marks) == _canon(local_tree, local_marks):
        return False
    remap = category_map(local_tree, tree)
    cfg.set(FOLDERS_KEY, tree)
    cfg.set(DELETED_KEY, marks)
    try:
        from core.library import get_library
        lib = get_library()
        for g in lib.all_games():
            new = remap(g.category or "")
            if new != (g.category or ""):
                lib.update_game_fields(g.id, category=new)
    except Exception:
        logger.warning("Library folders: the games were not moved with their folders", exc_info=True)
    try:
        from core.archive_games import archived_games, file_archived
        for a in archived_games():
            new = remap(a.entry.category or "")
            if new != (a.entry.category or ""):
                file_archived(a, new)
    except Exception:
        logger.warning("Library folders: the Not installed games were not moved with their folders", exc_info=True)
    logger.info("Library folders brought in step with another PC's")
    return True
