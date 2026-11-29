"""
SaveSync - A game's own card, kept with its saves.

Every backup folder (``backups/<folder>/``) holds a game's saves - ``index.json``, one row per backup - and,
beside them, the game's card: ``game.json``. Two files with one gateway, the game's id and its folder: the
rows never carry the card and the card never carries the rows. The card is the record the library keeps for
the game (its export, ``GameEntry.to_dict()``): title, tags and genres, description, developer, playtime,
rating, the program it runs from.

It is what lets a game outlive its place in the library. Removing a game keeps its backups, and with this its
card stays with them: the Library's "Not installed" view lists those games from here, editing one rewrites
that game's file and no other, and "Add to library" puts the record back under its own id - the id its
backups are filed under, so they are its backups again at once.

``game.json``::

    {"format": 1, "saved_at": "...",
     "game": {...the card...},
     "machines": {"<machine id>": {"installed": true, "exe_path": "...", "seen_at": "..."}}}

"machines" because installed is a fact about ONE computer: the same game can be in the library on one and
not on another. Each machine writes only its own line, so taking a game out of the library here never says
it is gone from the other one, and putting it back uses the program THIS machine ran it from first.

What changes on every sync is left out of the card (VOLATILE_FIELDS): a card rewritten by each sync would
ask for the next one. A file is only written when what it says has changed.
"""
import copy
import json
import logging
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from core.constants import BACKUP_DIR

logger = logging.getLogger(__name__)

RECORD_NAME = "game.json"
_FORMAT = 1

# Sync bookkeeping, not the game: changes on every backup or sync, and means nothing to another machine.
VOLATILE_FIELDS = frozenset({
    "sync_status", "last_synced", "last_backed_up", "machine_id",
    "cloud_metadata", "pending_local_wins",
})

_lock = threading.Lock()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def this_machine() -> str:
    try:
        from core.machine import get_machine_id
        return get_machine_id() or ""
    except Exception:
        return ""


def _canon(value) -> str:
    """One spelling for a comparison: key order and container types do not make two cards different."""
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


# ── The file ───────────────────────────────────────────────────────────────────

def record_path(folder: str) -> Path:
    return BACKUP_DIR / folder / RECORD_NAME


def record_of(entry) -> dict:
    """The card of a library entry: everything it holds but the sync bookkeeping."""
    d = entry.to_dict() if hasattr(entry, "to_dict") else dict(entry)
    return {k: v for k, v in d.items() if k not in VOLATILE_FIELDS}


def read_card(folder: str) -> Optional[dict]:
    """The whole file - card and machines - or None when there is none (or it cannot be read)."""
    if not folder:
        return None
    try:
        with open(record_path(folder), encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        logger.warning(f"Game card unreadable in {folder}: {e}")
        return None
    return data if isinstance(data, dict) and isinstance(data.get("game"), dict) else None


def read_record(folder: str) -> Optional[dict]:
    card = read_card(folder)
    return dict(card["game"]) if card else None


def write_card(folder: str, record: dict, *, installed: Optional[bool] = None,
               exe_path: str = "", relayed: Optional[dict] = None) -> bool:
    """Write *record* as the card in *folder*, and - when *installed* is given - this machine's line.

    Only beside saves that exist (the folder is the archive's, never made here). True when the file changed.
    The other machines' lines are kept as they are: each machine speaks for itself - *relayed* ({machine id:
    {"installed", "exe_path"}}) is another PC speaking for itself, read off the configuration file it wrote
    (merge_into_cards); it never sets this machine's line. A line is sync bookkeeping, never shown: which PC it
    is does not matter, only that it is not this one."""
    if not folder or not record:
        return False
    path = record_path(folder)
    if not path.parent.is_dir():
        return False
    with _lock:
        old = read_card(folder) or {}
        machines = copy.deepcopy(old.get("machines") or {})
        mine_changed = False
        mid = this_machine()
        if installed is not None and mid:
            before = machines.get(mid) or {}
            line = {"installed": bool(installed),
                    "exe_path": exe_path or before.get("exe_path", "")}
            if {k: before.get(k) for k in line} != line:
                machines[mid] = {**line, "seen_at": _now()}
                mine_changed = True
        for other, said in (relayed or {}).items():
            if not other or other == mid:
                continue
            before = machines.get(other) or {}
            line = {"installed": bool(said.get("installed")),
                    "exe_path": str(said.get("exe_path", "") or "") or before.get("exe_path", "")}
            if {k: before.get(k) for k in line} != line:
                machines[other] = {**line, "seen_at": _now()}
                mine_changed = True
        if not mine_changed and _canon(old.get("game")) == _canon(record):
            return False
        payload = {"format": _FORMAT, "saved_at": _now(), "game": record, "machines": machines}
        tmp = path.with_name(RECORD_NAME + ".tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2, sort_keys=True, default=str)
            os.replace(tmp, path)
        except OSError as e:
            logger.warning(f"Could not write the game card in {folder}: {e}")
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            return False
    return True


def remove_card(folder: str) -> None:
    """The card goes with the last of the saves it describes."""
    if folder:
        try:
            record_path(folder).unlink(missing_ok=True)
        except OSError as e:
            logger.debug(f"Could not remove the game card in {folder}: {e}")


def move_card(old_folder: str, new_folder: str) -> None:
    """The saves moved to another folder: the card follows them. A card already there is the current one
    (written by the game that lives there now) and wins."""
    if not old_folder or not new_folder or old_folder == new_folder:
        return
    src, dst = record_path(old_folder), record_path(new_folder)
    if not src.exists():
        return
    with _lock:
        try:
            if dst.exists() or not dst.parent.is_dir():
                src.unlink(missing_ok=True)
            else:
                os.replace(src, dst)
        except OSError as e:
            logger.debug(f"Could not move the game card {old_folder} -> {new_folder}: {e}")


# ── From the library ──────────────────────────────────────────────────────────

def write_from_library(folder: str, entry, installed: bool = True) -> bool:
    """*entry*'s card in *folder*, with this machine's line saying whether it is in the library here."""
    return write_card(folder, record_of(entry), installed=installed, exe_path=entry.exe_path or "")


def store_entry(entry, installed: bool = True) -> bool:
    """Keep *entry*'s card beside its saves. Nothing when it has none: a game with no backup has no archive
    for a card to stay in."""
    if entry is None or not getattr(entry, "id", ""):
        return False
    try:
        from core.backup import get_backup_manager
        folder = get_backup_manager().archive_folder_for_game(entry.id)
    except Exception:
        logger.debug("Game card: no backup manager to ask", exc_info=True)
        return False
    return write_from_library(folder, entry, installed=installed) if folder else False


def store_library(games=None) -> int:
    """Every library game's card, written where it is missing or out of date. How many changed."""
    if games is None:
        from core.library import get_library
        games = get_library().all_games()
    changed = 0
    for g in games:
        try:
            changed += bool(store_entry(g))
        except Exception:
            logger.debug(f"Game card of {getattr(g, 'name', '?')} not written", exc_info=True)
    if changed:
        logger.info(f"Game cards brought up to date beside the saves: {changed}")
    return changed


# ── Games that are archived, not installed ────────────────────────────────────

@dataclass
class ArchivedGame:
    """A game whose saves are in the archive and which is not in this machine's library."""
    entry: object                     # GameEntry built from the card (or from the newest backup row)
    folder: str                       # its backup folder
    card: Optional[dict] = None       # the whole game.json, when there is one
    installed_on: list = field(default_factory=list)   # other machines that have it in their library
    version: str = ""                 # the release's version token ("v1.05"), as a library card shows it
    # The program in *entry* is one THIS machine knows (its own line in the card, or a backup made here) - not one
    # a friend's backup or another machine's card named. Only such a program is put back with "Add to library".
    exe_trusted: bool = False


def _version_near(path: str) -> str:
    """core.save_detector.find_version_near for a path recorded on ANY system. The archive keeps paths as the
    machine that made them wrote them, and on Linux or macOS a Windows path ("D:\\Games\\Title v1.05\\Game.exe")
    is one single name with no folders in it - so its version was never found. Read with its own separators."""
    if not path:
        return ""
    from pathlib import PureWindowsPath
    from core.save_detector import find_version_near
    p = str(path)
    if "\\" in p:
        p = PureWindowsPath(p).as_posix()
    try:
        return find_version_near(p)
    except Exception:
        return ""


def version_for(entry, card: Optional[dict] = None, save_paths=(), exe_paths=()) -> str:
    """The version a not installed game's card shows: off its program's path, as a library card's - the one in
    the card, then the ones the machines ran it from - and, for a game whose backups never recorded a program,
    off the save folders those backups were taken from, which usually sit inside the release folder that
    carries it ("Title v1.05/Save")."""
    lines = (card or {}).get("machines") or {}
    mid = this_machine()
    # (first the program of a PC where it is installed now: what is played there is the current release - the one
    # this card had here is the one it was removed at)
    candidates = [(line or {}).get("exe_path", "") for m, line in lines.items()
                  if m != mid and (line or {}).get("installed")]
    candidates += [getattr(entry, "exe_path", "") or ""]
    candidates += [(line or {}).get("exe_path", "") for line in lines.values()]
    candidates += list(exe_paths)
    # (a version typed by hand in Add/Edit, for one of those programs - or for the game itself, with none)
    from core.library import manual_version
    overrides = getattr(entry, "version_overrides", None) or (card or {}).get("version_overrides") or {}
    for p in candidates + [""]:
        v = manual_version(overrides, p)
        if v:
            return v
    for p in candidates:
        v = _version_near(p)
        if v:
            return v
    for p in [*save_paths, *(getattr(entry, "save_paths", None) or [])]:
        # (a save FOLDER: the walk starts at its parent, so the folder itself is passed as the "file")
        v = _version_near(str(p).rstrip("\\/") + "/x")
        if v:
            return v
    return ""


def _keys(text) -> set:
    from core.constants import version_insensitive_slug
    s = str(text or "").strip()
    if not s:
        return set()
    out = {s.casefold()}
    slug = version_insensitive_slug(s)
    if slug:
        out.add(slug)
    return out


def _held_by_library(games) -> tuple[set, set]:
    """The folders and names the library's games answer to. An archive matching one is that game's (added
    again under a new id, its old backups adopted at the next launch): it is installed, not archived."""
    from core.constants import get_install_folder_name
    folders: set = set()
    names: set = set()
    for g in games:
        for f in (g.computed_folder_name, *(g.folder_history or [])):
            folders |= _keys(f)
        try:
            folders |= _keys(get_install_folder_name(g.exe_path or "", g.name, g.id, g.computed_folder_name))
        except Exception:
            pass
        for n in (g.name, *(g.name_history or []), *(getattr(g, "name_hints", None) or [])):
            names |= _keys(n)
    return folders, names


def archived_games() -> list:
    """One ArchivedGame per backup folder that no library game owns, by title. Read straight off the backup
    index (a few fields per row, no copies) and the folder's card; a folder with no card yet - a game removed
    before cards were kept - gets one built from its newest backup: its name and program, nothing more."""
    from core.backup import get_backup_manager
    from core.library import GameEntry, get_library
    bm = get_backup_manager()
    games = get_library().all_games()
    lib_ids = {g.id for g in games}
    held_folders, held_names = _held_by_library(games)
    units: dict = {}
    for gid, created, name, exe, history, folder, saves, origin in bm.archive_rows():
        if folder:
            units.setdefault(folder, []).append((gid, created, name, exe, history, saves, origin))
    mid = this_machine()
    out = []
    for folder, rows in units.items():
        if any(r[0] in lib_ids for r in rows) or (_keys(folder) & held_folders):
            continue
        newest = max(rows, key=lambda r: r[1])
        if _keys(newest[2]) & held_names:
            continue
        card = read_card(folder)
        entry = None
        if card:
            game = dict(card["game"])
            if game.get("id") not in {r[0] for r in rows}:
                game["id"] = newest[0]          # its saves are what it is found by
            try:
                entry = GameEntry.from_dict(game)
            except (TypeError, ValueError) as e:
                logger.warning(f"Game card in {folder} not usable: {e}")
        if card is not None and entry is not None:
            # (the card's program is this machine's only when this machine's own line says so)
            exe_trusted = bool((((card.get("machines") or {}).get(mid)) or {}).get("exe_path"))
        else:
            # No card: the program comes from the newest backup MADE HERE - a friend's backup or a download names a
            # program on another computer, and "Add to library" would make it the one Play starts.
            local = [r for r in rows if r[6] == "local" and r[3]]
            exe = max(local, key=lambda r: r[1])[3] if local else ""
            name = newest[2] or folder
            entry = GameEntry(id=newest[0], name=name, exe_path=exe,
                              name_history=[n for n in newest[4] if n] or [name],
                              computed_folder_name=folder)
            exe_trusted = bool(exe)
        others = [m for m, line in ((card or {}).get("machines") or {}).items()
                  if m != mid and (line or {}).get("installed")]
        row_saves = [p for r in sorted(rows, key=lambda r: r[1], reverse=True) for p in (r[5] or [])]
        out.append(ArchivedGame(entry=entry, folder=folder, card=card, installed_on=others,
                                version=version_for(entry, card, row_saves, exe_paths=[newest[3]]),
                                exe_trusted=exe_trusted))
    out.sort(key=lambda a: (a.entry.name or "").casefold())
    return out


def entry_to_restore(archived: ArchivedGame):
    """The library entry "Add to library" puts back: the card under its own id, with the program THIS machine
    ran it from when it ever did, and none of the sync state - that is this machine's to find out again."""
    e = copy.deepcopy(archived.entry)
    mine = ((archived.card or {}).get("machines") or {}).get(this_machine()) or {}
    if mine.get("exe_path"):
        e.exe_path = mine["exe_path"]
    elif not archived.exe_trusted:
        e.exe_path = ""         # a program another computer named: never made the one Play starts (Add/Edit opens)
    e.sync_status = "local_only"
    e.last_synced = None
    e.last_backed_up = None
    e.machine_id = None
    e.cloud_metadata = {}
    e.pending_local_wins = False
    return e


# What a card takes from the PC where the game is installed, whenever that PC has a value: the details of the game,
# which that PC - the one playing it - holds at their newest. Never a path, the program, the backup folder, nor
# what each PC counts for itself (playtime, last played: joined as for a library game, config_transfer._merge_game).
# Not the folder (category): which collection a game sits in here is this PC's own arrangement - a Not installed game
# may be filed in one by hand (file_archived) - so the other PC's fills it only while it is empty (_merge_game).
_THEIRS_FIELDS = ("description", "developer", "release_year", "store_url", "info_source", "engine", "appid")


def _take_theirs(entry, gd: dict) -> None:
    """*entry* (a Not installed card) brought up to date from *gd*, the entry of a PC where the game is installed."""
    from core.config_transfer import _merge_game
    _merge_game(entry, gd, "keep_local", machine_paths=False)       # (playtime, last played, histories, reviews...)
    name = str(gd.get("name", "") or "").strip()
    if name and name != entry.name:
        history = list(entry.name_history or [])
        for n in (entry.name, name):
            if n and n not in history:
                history.append(n)
        entry.name_history = history
        entry.name = name
    for field_name in _THEIRS_FIELDS:
        value = gd.get(field_name)
        if value not in (None, "", [], {}):
            setattr(entry, field_name, value)
    if gd.get("tags"):
        entry.tags = list(dict.fromkeys(str(x) for x in gd["tags"] if x))
    if gd.get("languages"):
        from core.library import normalize_languages
        entry.languages = normalize_languages(list(gd["languages"]))
    overrides = gd.get("version_overrides")
    if isinstance(overrides, dict) and overrides:
        mine = dict(entry.version_overrides or {})
        mine.update({p: str(v).strip()[:80] for p, v in overrides.items()
                     if isinstance(p, str) and isinstance(v, str) and v.strip()})
        entry.version_overrides = mine
    theirs = [r for r in (gd.get("reviews") or []) if isinstance(r, dict)]
    if theirs:
        from core.library import review_identity
        ids = {review_identity(r) for r in theirs}
        entry.reviews = theirs + [r for r in (entry.reviews or [])
                                  if isinstance(r, dict) and review_identity(r) not in ids]


def merge_into_cards(game_dicts, machine_id: str = "") -> int:
    """Another PC's library entries (core.config_sync) that are NOT in this library. Each one this PC has only in its
    archive - Not installed here - is installed on that PC, which plays it: its card beside the saves takes that PC's
    details without a question (_take_theirs - title, description, tags, languages, version typed by hand...; no
    path), and gets that PC's line (*machine_id*: installed, the program it runs from there - which is where the card's
    version is read, see version_for). Installed is a fact about one computer, so the game stays Not installed here:
    nothing is added to the library, and this machine's line is left as it is. A card whose line says that PC has
    the game, for a title its library no longer has, has the line turned to not installed. A title with no archive
    here is left alone. Matched by title, through both sides' earlier titles too. How many cards changed."""
    from core.launch_trust import is_unc_path
    by_name: dict = {}
    for gd in game_dicts or []:
        name = str((gd or {}).get("name", "") or "").strip().casefold()
        if name:
            by_name.setdefault(name, gd)
    for gd in game_dicts or []:                    # (an earlier title of theirs: after the current ones)
        for old in (gd or {}).get("name_history") or []:
            key = str(old or "").strip().casefold()
            if key:
                by_name.setdefault(key, gd)
    mid = this_machine()
    changed = 0
    for a in archived_games():
        names = [a.entry.name or "", *(getattr(a.entry, "name_history", None) or [])]
        gd = next((by_name[n.strip().casefold()] for n in names if n and n.strip().casefold() in by_name), None)
        lines = (a.card or {}).get("machines") or {}
        if gd is None:
            # not in that PC's library: if its line says it is, it is not any more
            if machine_id and (lines.get(machine_id) or {}).get("installed"):
                changed += bool(write_card(a.folder, record_of(a.entry),
                                           relayed={machine_id: {"installed": False}}))
            continue
        entry = copy.deepcopy(a.entry)
        try:
            _take_theirs(entry, gd)
        except Exception:
            logger.debug(f"Card of {a.entry.name!r} not brought up to date", exc_info=True)
            continue
        exe = str(gd.get("exe_path", "") or "")
        relayed = ({machine_id: {"installed": True, "exe_path": "" if is_unc_path(exe) else exe}}
                   if machine_id else None)
        record = record_of(entry)
        if a.card is None and _canon(record) == _canon(record_of(a.entry)) and not relayed:
            continue                    # (nothing new: a folder with no card is not given one for nothing)
        if lines.get(mid) is None and a.exe_trusted:
            # A first line for this machine: what the backups made here said - the game is not installed, and the
            # program it ran from here is still the one "Add to library" puts back.
            wrote = write_card(a.folder, record, installed=False, exe_path=a.entry.exe_path or "", relayed=relayed)
        else:
            wrote = write_card(a.folder, record, relayed=relayed)
        changed += bool(wrote)
    if changed:
        logger.info(f"Not installed game cards brought up to date from another PC's library: {changed}")
    return changed


def file_archived(archived: ArchivedGame, category: str) -> bool:
    """Put a Not installed game in a folder of the Library's sidebar - a collection may hold games not installed yet -
    or out of every folder with "". Written on its card beside the saves, where a library game keeps it in its
    entry; the folder views show it beside the installed ones. This machine's line is left as it is (one first made
    for a game with no card yet says what its backups said, as merge_into_cards does). True when the card changed."""
    entry = copy.deepcopy(archived.entry)
    entry.category = category or ""
    record = record_of(entry)
    if ((archived.card or {}).get("machines") or {}).get(this_machine()) is None and archived.exe_trusted:
        return write_card(archived.folder, record, installed=False, exe_path=archived.entry.exe_path or "")
    return write_card(archived.folder, record)


def move_archived_folder(old_path: str, new_path: str) -> int:
    """A folder of the sidebar renamed or moved (*new_path*: where it is now) or deleted (*new_path* ""): the Not
    installed games filed in it, or in a folder below it, follow it - as the library's games do - or come out of
    every folder. How many cards changed."""
    if not old_path:
        return 0
    changed = 0
    for a in archived_games():
        cat = a.entry.category or ""
        if cat == old_path or cat.startswith(old_path + "/"):
            changed += bool(file_archived(a, (new_path + cat[len(old_path):]) if new_path else ""))
    return changed


def save_archived(archived: ArchivedGame, edited) -> bool:
    """An edit of a game that is not installed: its card is rewritten - that game's file and no other. This
    machine's line says it is not installed here (editing a card installs nothing) and records the program set in
    the edit: one the player chose on this machine, so "Add to library" may put it back."""
    return write_card(archived.folder, record_of(edited), installed=False, exe_path=edited.exe_path or "")
