"""
SaveSync - Save File Detector
Multi-strategy heuristic detection of save data locations.

Strategies (in order of confidence):
1. Process open-file tracking (live, highest accuracy)  
2. Engine-specific known paths (RenPy, RPGMaker, Unity, Unreal, etc.)
3. Filesystem scan of common save locations
4. Windows Registry (HKCU\\Software)
5. Relative paths near exe (game/saves, saves/, data/, etc.)
"""
import logging
import os
import platform
import re
import time
from pathlib import Path
from dataclasses import dataclass
from typing import Optional, Union, List, Set, Dict

from core.constants import (
    SAVE_FOLDER_HINTS, WATCH_PATHS_TEMPLATES, SKIP_EXTENSIONS,
    DETECTION_SKIP_EXTENSIONS, SKIP_FILENAME_STEMS,
    is_chromium_internal_dir, strip_version_tokens, extract_version_token,
    locate_version_token,
    CAMEL_SPLIT_RE, match_slug, slug_weight,
)
from core.config_manager import get_config
from core import is_relative_to as _is_relative_to
from core import win_open_files
import i18n

# _is_valid_save_context's strict gate: a folder's OWN NAME must be an EXACT
# match against this (not just contain one of these words, the way the
# coarser effective_save_hints() check above it does) before a generic-named
# game or a no-game-context path is trusted at all. Deliberately narrower
# than, and NOT sourced from, the user-extensible Settings hint list — this
# is the precision boundary that check exists to enforce, not something a
# Settings edit should be able to loosen. Was defined twice, verbatim, in
# the two branches that use it; consolidated here.
_STRONG_SAVE_FOLDER_NAMES = ('saves', 'save', 'savedata', 'save_data', 'savegame', 'save_game')


def effective_save_hints() -> list[str]:
    """SAVE_FOLDER_HINTS plus whatever the user added in Settings, deduped
    case-insensitively — the built-in defaults are ALWAYS present in the
    result no matter what is stored in config, so clearing the Settings
    textbox (accidentally or on purpose) can never leave detection with
    zero hint words.

    This matters because config.get(key, default)'s own fallback only
    covers the key being entirely ABSENT: Settings persists this key on
    every save, even as an empty list, and ConfigManager.get is a plain
    dict.get underneath — once the key exists, its stored value (empty or
    not) wins over the fallback default forever. Without this union, a
    save/clear-then-save in Settings would silently turn off save-folder
    auto-detection for every game. Treating the stored list as ADDITIONS
    on top of the fixed baseline, never a replacement, also means the
    baseline entries are effectively read-only: the user can extend
    detection from Settings, but cannot narrow it below the defaults."""
    try:
        extra = get_config().get("save_folder_hints", []) or []
    except Exception:
        extra = []
    out = list(SAVE_FOLDER_HINTS)
    seen = {h.lower() for h in out}
    for h in extra:
        hl = (h or "").strip().lower()
        if hl and hl not in seen:
            seen.add(hl)
            out.append(hl)
    return out

# Module-level cancel support for long-running scans.
# Set by UI when the user clicks cancel; checked by _scan_dir between
# directory iterations so the thread exits promptly.
#
# Cancellation is EPOCH-based, not a latching flag: cancel_detection()
# bumps a global counter, and every detection run snapshots the counter
# when it starts (per thread). A run is cancelled only if the counter
# advanced AFTER its snapshot — i.e. cancels only hit scans that were
# in flight when the user clicked cancel. The previous latching Event
# stayed set until the add-game dialog happened to reset it, so one
# cancelled dialog scan silently emptied every later background scan
# (live tracking found paths, expand_selectable_paths dropped them all,
# and the auto-scan review dialog never had anything to show).
import threading as _threading
_cancel_lock = _threading.Lock()
_cancel_epoch = 0                    # bumped by cancel_detection()
_run_epoch = _threading.local()      # per-thread snapshot taken at run start

def cancel_detection():
    """Signal all in-flight scans to abort as soon as possible."""
    global _cancel_epoch
    with _cancel_lock:
        _cancel_epoch += 1

def reset_cancel():
    """Mark the calling thread as starting a fresh run (pre-epoch API kept
    for existing callers; _begin_detection_run does this automatically)."""
    _begin_detection_run()

def _begin_detection_run():
    """Snapshot the cancel epoch for the calling thread. Only cancels
    issued after this point affect the thread's current run."""
    _run_epoch.value = _cancel_epoch

def _is_cancelled() -> bool:
    snap = getattr(_run_epoch, "value", None)
    if snap is None:
        # First check on a thread that never snapshotted (helpers called
        # outside detect_save_paths): treat it as the start of a run.
        _run_epoch.value = snap = _cancel_epoch
    return _cancel_epoch > snap

logger = logging.getLogger(__name__)

_SYSTEM = platform.system()

# Extensions that are definitely save file formats (boost score when found).
# ".dat" removed on purpose: it's in DETECTION_SKIP_EXTENSIONS now (too noisy
# as a detection signal — engine data, installers, caches all use it).
# ".json" removed too: RPG Maker MV/MZ ship their entire game database as
# .json data files — presence of .json is NOT evidence of a save folder.
_SAVE_EXTENSIONS = frozenset({
    ".sav", ".save", ".cfg", ".ini", ".xml", ".db", ".sqlite",
    ".rpgsave", ".rxdata", ".rvdata", ".rvdata2", ".rgssad",  # RPGMaker XP/VX/VX Ace
    ".save.gz", ".bak",
    ".lsd",   # RPG2000/2003
    ".p",     # some Ren'Py
})

# Directories to always skip during scan. Shared game-asset/VCS names live in
# core.skip_dirs and are reused by the backup content-walk under
# _BACKUP_SKIP_DIRS; the scan set adds OS/system/browser/AV/app folders.
from core.skip_dirs import SCAN_SKIP_DIRS as _SKIP_DIRS
from core.skip_dirs import is_renpy_sync_mirror, renpy_sync_between  # noqa: F401  (re-exported)
from core.skip_dirs import engine_data_between, is_unity_runtime_data  # noqa: F401  (re-exported)
from core.skip_dirs import is_own_data_path, is_os_virtual_location, is_steam_client_data, is_wine_internal_path

# Generic exe stems that are meaningless as search terms or context.
# Shared across save detection and API search.
#
# Composed from core.exe_stems rather than typed out: the generic TITLES
# ("game.exe", "launcher.exe" — real game executables with an uninformative
# name), the generic DIRECTORY names used by the folder walk-up, and the
# installer/updater/helper families, which are meaningless as a title for the
# same reason they are noise to the folder scan. Every separator spelling
# ("game update" / "game_update" / "gameupdate") is generated there, so a new
# entry is written once and lands in every pass that asks about exe names.
from core.exe_stems import (
    GENERIC_TITLE_STEMS as _GENERIC_TITLE_STEMS,
    GENERIC_DIR_STEMS as _GENERIC_DIR_STEMS,
    INSTALLER_STEMS as _INSTALLER_STEMS,
    UPDATER_STEMS as _UPDATER_STEMS,
    HELPER_TOOL_STEMS as _HELPER_TOOL_STEMS,
    AMBIGUOUS_TOOL_STEMS as _AMBIGUOUS_TOOL_STEMS,
    unreal_install_root as _unreal_install_root,
)

GENERIC_EXE_STEMS = (
    _GENERIC_TITLE_STEMS | _GENERIC_DIR_STEMS
    | _INSTALLER_STEMS | _UPDATER_STEMS
    | _HELPER_TOOL_STEMS | _AMBIGUOUS_TOOL_STEMS
)
# Internal alias so save_detector's existing references work unchanged
_GENERIC_EXE_STEMS = GENERIC_EXE_STEMS

# Folder names that are install roots / container dirs, never a game title.
# Only used by derive_display_name's folder walk-up (kept separate from
# GENERIC_EXE_STEMS, which also drives save-detection scoring).
_CONTAINER_DIR_NAMES = frozenset({
    'games', 'giochi', 'steamapps', 'downloads', 'download', 'documents',
    'program files', 'program files (x86)', 'programdata', 'users', 'public',
    'appdata', 'local', 'roaming', 'locallow',
})

# A DLsite product code and nothing else ("RJ01234567"): it identifies a release, it does not name a game.
_DLSITE_CODE_ONLY_RE = re.compile(r'^(?:RJ|RE|VJ)\d{4,10}$', re.IGNORECASE)
_DLSITE_CODE_RE = re.compile(r'(?<![A-Za-z0-9])(?:RJ|RE|VJ)\d{4,10}(?![0-9])', re.IGNORECASE)


def dlsite_code_near(exe_path: str) -> str:
    """The DLsite product code a program's own file name carries ("RJ01234567.exe", "SomeGame_RJ01234567.exe"),
    upper-cased, or "". For the web search, which goes straight to the product page with one."""
    try:
        m = _DLSITE_CODE_RE.search(Path(exe_path).stem)
    except (OSError, ValueError, TypeError):
        return ""
    return m.group(0).upper() if m else ""


# The folders that hold the user accounts: Users (Windows, macOS) and home (Linux).
_PROFILE_PARENT_NAMES = frozenset({'users', 'home'})
_HOME_KEY: Optional[str] = None


def is_user_profile_dir(path) -> bool:
    """*path* is a user's own folder - right below Users or home, or this user's home wherever it is.

    Its name is the account's, usually the person's, and never a game's title. The walks up from a game's
    executable (install_folder_title, find_version_near, the web search's folder hint) stop when they reach it:
    with "Users" itself listed as a container but not the folder right below it, a game whose folders were all
    generic ("Desktop/Game/Game.exe", "Downloads/Game.exe") was named after the account - and that name went into
    the library, the backup folder, and the web search's query."""
    global _HOME_KEY
    try:
        p = Path(path)
        if p.parent != p and p.parent.name.casefold() in _PROFILE_PARENT_NAMES:
            return True
        if _HOME_KEY is None:
            try:
                _HOME_KEY = os.path.normcase(str(Path.home()))
            except (RuntimeError, OSError, KeyError):
                _HOME_KEY = ""
        return bool(_HOME_KEY) and os.path.normcase(str(p)) == _HOME_KEY
    except (OSError, ValueError, TypeError):
        return False


def resolve_case_insensitive(path_input: Union[str, Path]) -> Path:
    """Resolve a filesystem path case-insensitively on case-sensitive filesystems (ext4/btrfs).

    If the path exists as given, returns Path(path_input).resolve().
    Otherwise, traverses path components from the root, matching each
    component case-insensitively against actual directory entries on disk.
    """
    p = Path(path_input)
    try:
        if p.exists():
            return p.resolve()
    except (OSError, ValueError):
        pass

    parts = p.parts
    if not parts:
        return p

    current = Path(parts[0])
    try:
        if not current.exists():
            return p
    except (OSError, ValueError):
        return p

    for segment in parts[1:]:
        exact = current / segment
        try:
            if exact.exists():
                current = exact
                continue
        except (OSError, ValueError):
            pass

        found = None
        try:
            if current.is_dir():
                target_lower = segment.lower()
                for entry in current.iterdir():
                    if entry.name.lower() == target_lower:
                        found = entry
                        break
        except (OSError, PermissionError):
            pass

        if found is not None:
            current = found
        else:
            current = exact

    try:
        if current.exists():
            return current.resolve()
    except (OSError, ValueError):
        pass
    return current


def path_identity(path_str: str) -> str:
    """Identity key for a detected save path, for de-duplication.

    Collapses case, separator, and symlink variations across platforms:
    - Virtual registry keys ('registry:HKCU\\...') are normalized with standard slashes & lowercase.
    - Filesystem paths on POSIX/Linux are resolved against actual on-disk casing if present.
    - On Windows, normcase normalizes case and separators.
    """
    if not path_str:
        return ""
    s = str(path_str).strip()
    if s.lower().startswith("registry:"):
        return s.replace("/", "\\").lower()
    try:
        norm = os.path.normpath(s)
        if platform.system() == "Windows":
            return os.path.normcase(norm)
        else:
            resolved = resolve_case_insensitive(norm)
            return str(resolved)
    except (OSError, ValueError, AttributeError):
        return s.lower()


def dedupe_paths(paths) -> list[str]:
    """*paths* with case/separator-equivalent duplicates removed, order and
    first-seen spelling preserved (see path_identity)."""
    seen: set[str] = set()
    result: list[str] = []
    for p in paths or []:
        key = path_identity(p)
        if not key or key in seen:
            continue
        seen.add(key)
        result.append(p)
    return result


def drop_excluded_paths(paths, game_id: str = "", extra_excluded=()) -> list[str]:
    """*paths* without the ones the user excluded: the folders trashed for *game_id* (Settings
    lists them as excluded paths) and *extra_excluded* - this session's deletions, in a panel
    that has not been saved yet. EXACT, like is_rejected_save_path: a folder inside an excluded
    one is judged on its own. Case/separator spellings of one folder are the same folder (see
    path_identity). For the places that take what a scan found as it is."""
    excluded: list[str] = list(extra_excluded or [])
    if game_id:
        try:
            from core.config_manager import get_config
            excluded += list((get_config().get("auto_scan_deleted_paths", {}) or {}).get(game_id) or [])
        except Exception:
            pass
    keys = {path_identity(p) for p in excluded if p}
    if not keys:
        return list(paths or [])
    return [p for p in (paths or []) if path_identity(p) not in keys]


def _rule_key(path_str: str) -> str:
    """Cheap comparison key for the rejected-path rule: no disk access, so it
    can run on every filesystem event the watcher delivers."""
    s = str(path_str or "").strip()
    if s.lower().startswith("registry:"):
        return s.replace("/", "\\").lower()
    return os.path.normcase(os.path.normpath(s))


def is_rejected_save_path(game_id: str, path: str, confirmed_paths=None) -> bool:
    """True when the user trashed exactly *path* as a save location for
    *game_id* (config ``auto_scan_deleted_paths``) and it is not a save path of
    the game now.

    EXACT, on purpose: rejecting a folder does not reject what is inside it.
    The game's main folder can be a false positive while the save folder under
    it is the real thing, and trashing the first must never hide the second —
    the same rule the proposal filter (filter_selectable_paths) has always had.

    That answer used to be read only where candidates were PROPOSED, so a
    rejected folder kept being detected, queued and logged by the watcher and
    by live tracking all the same. This is the one question those places ask.
    A path the game lists as a save path today wins (a folder can be kept after
    an earlier session trashed it, spelled differently).
    """
    if not game_id or not path:
        return False
    try:
        from core.config_manager import get_config
        raw = (get_config().get("auto_scan_deleted_paths", {}) or {}).get(game_id)
    except Exception:
        return False
    if not raw:
        return False
    key = _rule_key(path)
    if key not in {_rule_key(p) for p in raw if p}:
        return False
    if confirmed_paths is None:
        try:
            from core.library import get_library
            entry = get_library().get_by_id(game_id)
            confirmed_paths = list(entry.save_paths or []) if entry else []
        except Exception:
            confirmed_paths = []
    return key not in {_rule_key(p) for p in confirmed_paths or [] if p}


def _clean_ancestor_folder_name(n: str) -> str:
    """A folder name reduced to a title: version/build markers and
    surrounding brackets stripped ("[RJ123456] Super Game v1.2" → "Super
    Game"), then a TRAILING run of release decorations ("… - Win", "… PC
    ENG") peeled token-by-token from the end only, so interior punctuation
    of real titles survives (a hyphenated title keeps its hyphen; "Game
    v1.2 - Win" reduces to just "Game"). Shared by derive_display_name's
    main match and its one-level-up "fuller name" check.
    """
    # The whole version marker first ("v0_7_1EA" - strip_version_tokens alone stops at
    # "v0_7" and would leave "_1EA" on the title), then the generic strip for
    # everything it knows. strip_version_tokens itself is untouched: it also builds
    # the cloud-folder identity of a game, which must not change.
    span = locate_version_token(n)
    if span:
        n_for_strip = n[:span[0]].rstrip(' ._-([') + ' ' + n[span[1]:].lstrip(')] ')
    else:
        n_for_strip = n
    cleaned = strip_version_tokens(n_for_strip)
    cleaned = re.sub(r'[\[\]\(\)\{\}]', ' ', cleaned)
    cleaned = re.sub(r'\s{2,}', ' ', cleaned).strip(' ._-')
    try:
        from core.game_sources.common import _RELEASE_NOISE, _TRAILING_MARKERS
        while True:
            m = re.search(r'[\s._\-–—]+([A-Za-z0-9]+)\s*$', cleaned)
            if not m:
                break
            token = m.group(1).lower()
            if token not in _RELEASE_NOISE and token not in _TRAILING_MARKERS:
                break
            cleaned = cleaned[:m.start()].rstrip(' ._-–—')
    except Exception:
        pass
    return cleaned or n


def spaced_title(name: str) -> str:
    """A file or folder name read as a title: the underscores standing for spaces in it ("Holy_Avatar",
    "My_Game") turned back into spaces, runs of spaces made one. A name taken from disk - an exe, a
    shortcut, an install folder - reached the Name field as written, underscores and all, wherever it
    came from (dropped in, picked, a folder dropped on the library, a game detected running)."""
    if not name or "_" not in name:
        return name
    return re.sub(r"\s{2,}", " ", name.replace("_", " ")).strip() or name


def derive_display_name(exe_path: str, fallback: str = "") -> str:
    """Best human display name for a game executable.

    Uses the exe stem unless it is a generic name ("game", "launcher",
    "start"…). In that case it walks UP the folder structure — same idea as
    the save-search hints — and returns the nearest non-generic folder name
    (version tokens stripped), so a game is never labeled "Game" or
    "Launcher". Falls back to *fallback*, then to the raw stem.

    A release is often unpacked one folder deeper than its own full name —
    "Some Game Title v2.70b/Some/Game.exe" — and stopping at the very first
    match alone would return just "Some", quietly dropping the rest of a
    real title that happens to live one level further up. So the immediate
    parent of the matched folder is checked too: if ITS cleaned name
    genuinely EXTENDS the match (same word, more after it — never a merely
    longer, unrelated ancestor), that fuller name is preferred.
    """
    try:
        p = Path(exe_path)
        stem = p.stem.strip()
        # An Unreal Engine game's binary is named after the engine PROJECT ("Project-Win64-Shipping"),
        # which is not the title: its title is the install folder, three levels above it.
        unreal_root = _unreal_install_root(exe_path)
        if stem and stem.lower() not in _GENERIC_EXE_STEMS and unreal_root is None:
            # The program's own name, cleaned the way a folder's is: the version and the DLsite code it may carry
            # are not the title ("SomeGame_v1.05", "RJ01234567_SomeGame" -> "SomeGame") - they are read
            # from it instead (find_version_near, the web search's code hint). A name that is nothing but a code
            # ("RJ01234567.exe") says no title at all: the folder does.
            # An abbreviation ("ab-eng.exe" -> "ab") is no title either when the folder has a full one: three
            # letters or digits or fewer - the same floor the web search sets for a hint worth sending.
            cleaned = _clean_ancestor_folder_name(stem)
            from core.constants import match_slug, slug_weight
            if (cleaned and cleaned.lower() not in _GENERIC_EXE_STEMS
                    and not _DLSITE_CODE_ONLY_RE.match(cleaned)):
                if slug_weight(match_slug(cleaned)) > 3:
                    return spaced_title(cleaned)
                return spaced_title(install_folder_title(exe_path) or cleaned)
            return spaced_title(install_folder_title(exe_path) or fallback or stem)
        # Generic stem → nearest meaningful ancestor folder name
        return spaced_title(install_folder_title(exe_path) or fallback or stem)
    except (OSError, ValueError):
        return spaced_title(fallback or Path(exe_path).stem)


def install_folder_title(exe_path: str, past_containers: bool = True) -> str:
    """The install folder's name as a title - the nearest folder above the executable that is neither generic (``data``, ``bin``, ``win64``,
    ``game``…: where an engine keeps its runtime, or what a build is called) nor a container (``steamapps``, ``common``, ``Games``,
    ``Program Files``, ``Downloads``, ``Users``…), with version and release decoration taken off. "" when there is none. Pure string work.

    What derive_display_name falls back to when the executable's own name says nothing; and, kept beside the detected name, a reference that
    needs no list of engines to be right - for the programs a list of known player names has not met yet.

    *past_containers*: a name has to come from SOMEWHERE, so derive_display_name goes on up past a container to whatever is above it. A
    reference does not: once the walk reaches ``Games`` or ``Downloads`` the folder it came from was no install at all, and what lies above
    (a user's name, a drive) is not the game's title - nothing is better than that."""
    try:
        p = Path(exe_path)
        unreal_root = _unreal_install_root(exe_path)
        cur = unreal_root if unreal_root is not None else p.parent
        while cur != cur.parent:
            if is_user_profile_dir(cur):
                return ""           # a user's own folder: the game's folders ran out below it (see is_user_profile_dir)
            n = cur.name.strip()
            nl = n.lower()
            if n and nl not in _GENERIC_EXE_STEMS and nl not in _CONTAINER_DIR_NAMES:
                best = _clean_ancestor_folder_name(n)
                grandparent = cur.parent
                if grandparent != grandparent.parent and not is_user_profile_dir(grandparent):
                    pn = grandparent.name.strip()
                    pnl = pn.lower()
                    if pn and pnl not in _GENERIC_EXE_STEMS and pnl not in _CONTAINER_DIR_NAMES:
                        fuller = _clean_ancestor_folder_name(pn)
                        if (fuller.lower() != best.lower()
                                and fuller.lower().startswith(best.lower())
                                and not fuller[len(best):len(best) + 1].isalnum()):
                            best = fuller
                return best
            if nl in _CONTAINER_DIR_NAMES and not past_containers:
                return ""
            cur = cur.parent
    except (OSError, ValueError, TypeError):
        pass
    return ""


def find_version_near(exe_path: str) -> str:
    """The version token nearest an exe's own install folder.

    Walks the same ground derive_display_name does — checking each
    ancestor while skipping generic/container names, then ALSO one level
    past the matched title folder — so the version shown always
    corresponds to whichever folder actually produced the display name,
    not a separately-drifting guess. A release nested one folder deeper
    than its own full name ("Some Game Title v2.70b/Some/Game.exe")
    carries its version on the OUTER folder; checking only the immediate
    parent (the old behavior) missed it entirely — confirmed on exactly
    that shape of real folder.
    """
    try:
        cur = Path(exe_path).parent
        while cur != cur.parent:
            if is_user_profile_dir(cur):
                break               # the same boundary as install_folder_title: an account is not a release
            n = cur.name.strip()
            if n:
                token = extract_version_token(n)
                if token:
                    return token
            nl = n.lower()
            if n and nl not in _GENERIC_EXE_STEMS and nl not in _CONTAINER_DIR_NAMES:
                # The matched title folder itself carried no version —
                # check exactly one level further up too (the nested-
                # release case above), then stop: anything past that
                # belongs to some other, unrelated ancestor.
                parent_dir = cur.parent
                if parent_dir != parent_dir.parent and not is_user_profile_dir(parent_dir):
                    pn = parent_dir.name.strip()
                    if pn:
                        token = extract_version_token(pn)
                        if token:
                            return token
                break
            cur = cur.parent
    except (OSError, ValueError):
        pass
    # The folders say none: the program's own file name may ("SomeGame_v1.05.exe"). Its NAME only - the version
    # written inside an executable is, for most of these games, the engine's runtime (WOLF, NW.js, Unity…), not
    # the game's, and is never read.
    try:
        return extract_version_token(Path(exe_path).stem)
    except (OSError, ValueError, TypeError):
        return ""


def display_name_for_added_file(path: str) -> str:
    """Display name for a file the user added by drag-drop or file picker: an
    executable walks generic stems ("nw", "game"…) up to the install-folder
    name via derive_display_name, while a shortcut (.lnk/.url, or .desktop on
    Linux) keeps its filename stem. Single source of truth for every add entry
    point — including Unix binaries, which are typically extension-less and
    named exactly like the generic stems this is here to replace."""
    from core.resolvers import is_executable_file, is_shortcut_file
    p = Path(path)
    if is_shortcut_file(p):
        return spaced_title(p.stem)
    if is_executable_file(p):
        return derive_display_name(path)
    return spaced_title(p.stem)


# ── Engine-specific paths ─────────────────────────────────────────────────────

def _renpy_container_roots() -> list[Path]:
    """Ren'Py roaming save containers: AppData/RenPy/<GameFolder> on
    Windows, ~/.renpy/<GameFolder> on Linux, plus ~/Library/RenPy on macOS.
    Same engine host everywhere — only the base directory differs. Shared by
    the name-matched engine scan and the temporal-correlation discovery."""
    roots: list[Path] = []
    if _SYSTEM == "Windows":
        appdata = os.getenv("APPDATA", "")
        if appdata:
            roots.append(Path(appdata) / "RenPy")
    else:
        _home = Path.home()
        roots.append(_home / ".renpy")
        if _SYSTEM == "Darwin":
            roots.append(_home / "Library" / "RenPy")
    return roots


def _latest_write_ts(path_str: str, max_entries_scanned: int = 400) -> float:
    """Most recent mtime across a folder: itself, its direct children (files
    AND subdirs) and one bounded level down — the measuring companion of
    _dir_has_recent_activity, for timestamp CORRELATION between folders."""
    latest = 0.0
    try:
        p = Path(path_str)
        if p.is_file():
            return p.stat().st_mtime
        if not p.is_dir():
            return 0.0
        latest = p.stat().st_mtime
        count = 0
        for child in p.iterdir():
            count += 1
            if count > max_entries_scanned:
                break
            try:
                ts = child.stat().st_mtime
                if ts > latest:
                    latest = ts
                if child.is_dir():
                    for sub in child.iterdir():
                        count += 1
                        if count > max_entries_scanned:
                            break
                        try:
                            ts = sub.stat().st_mtime
                            if ts > latest:
                                latest = ts
                        except OSError:
                            continue
            except OSError:
                continue
    except OSError:
        pass
    return latest


def correlated_engine_paths(exe_path: str, known_paths: list[str],
                            since_ts: float, window_s: Optional[float] = None,
                            anchor_ts: Optional[float] = None,
                            own_game_id: str = "") -> list[str]:
    """Engine-container folders claimed by TEMPORAL correlation.

    Some engines write the same save to two places at once — Ren'Py stores
    a copy under the install dir AND under Roaming/RenPy/<save_directory> —
    but the roaming folder's name comes from the game's INTERNAL title,
    which may share nothing with the library display name, so no amount of
    name matching can link them. What does link them is the CLOCK: the two
    writes land within the same instant. A container subfolder is claimed
    for this game when its latest write falls within *window_s* of the
    latest write in an already-associated path (*anchor_ts* when the caller
    just observed the event). The window is deliberately TIGHT: a same-game
    double write lands milliseconds apart — the narrowness is the
    false-positive guard. A bare fresh mtime is never enough: without a
    fresh write on the already-associated side there is no anchor.

    This is the POLL-side redundancy, scoped to the engine containers
    (cheap: a few dozen stats). The GENERIC any-root version lives in
    core.watcher — event-precise claims of name-filter-rejected events
    (_record_unattributed / _claim_correlated_for_anchor).

    Guards, in order: correlation must be enabled in Settings (it is off by
    default — see save_correlation_enabled); candidate must not already be
    covered by a known path; its activity must postdate the session
    (*since_ts*); it must correlate with the anchor; a folder whose name slug
    matches a DIFFERENT library game is never claimed; and it must contain
    selectable content.

    *window_s* defaults to the configured save_correlation_window_ms; an
    explicit value still wins, so a caller can correlate on its own terms.
    """
    from core.engines.game_engine import detect_engine
    # Decides whether ".dat" counts as content here — see
    # _selectable_skip_sets.
    _engine = detect_engine(exe_path=exe_path) if exe_path else ""
    from core.watcher import correlation_settings
    _enabled, _strong_s, _weak_s = correlation_settings()
    if not _enabled:
        return []
    if window_s is None:
        window_s = _strong_s

    known_fs = [k for k in (known_paths or [])
                if not k.lower().startswith("registry:")]
    if anchor_ts is None:
        anchor_ts = max((_latest_write_ts(k) for k in known_fs), default=0.0)
    if anchor_ts <= 0 or anchor_ts < since_ts - 2.0:
        return []          # nothing fresh on the associated side → no anchor

    known_norm = []
    for k in known_fs:
        try:
            known_norm.append(os.path.normcase(str(Path(k).resolve())))
        except OSError:
            known_norm.append(os.path.normcase(k))

    # Slugs of OTHER library games (name + exe stem): a container folder
    # nominally belonging to another title must never be claimed by this one.
    other_slugs: set = set()
    try:
        from core.library import get_library
        for g in get_library().all_games():
            if own_game_id and g.id == own_game_id:
                continue
            for term in (g.name, Path(g.exe_path).stem if g.exe_path else ""):
                s = match_slug((term or "").lower())
                if len(s) >= 4:
                    other_slugs.add(s)
    except Exception:
        pass

    results: list[str] = []
    for container in _renpy_container_roots():
        try:
            if not container.exists():
                continue
            for child in container.iterdir():
                if not child.is_dir():
                    continue
                try:
                    child_norm = os.path.normcase(str(child.resolve()))
                except OSError:
                    continue
                if any(child_norm == kn or child_norm.startswith(kn + os.sep)
                       or kn.startswith(child_norm + os.sep)
                       for kn in known_norm):
                    continue
                # Trailing numeric build suffix dropped before slugging
                base = re.sub(r'-\d+$', '', child.name)
                cslug = match_slug(base)
                if cslug and cslug in other_slugs:
                    continue
                cand_ts = _latest_write_ts(str(child))
                if cand_ts < since_ts - 2.0:
                    continue
                if abs(cand_ts - anchor_ts) > window_s:
                    continue
                if not path_has_backup_content(str(child), engine=_engine):
                    continue
                results.append(str(child))
                logger.info(
                    f"Correlated save folder claimed by write-time match "
                    f"(Δ={abs(cand_ts - anchor_ts):.1f}s): {child}")
        except OSError:
            continue
    return results


# TyranoScript's own save names, written beside the executable: the system
# flags, the numbered slots, and the quick and auto slots — all built from a
# prefix the game chooses for itself.
_TYRANO_SAVE_RE = re.compile(r"_(sf|tyrano_[a-z0-9_]*)\.sav$", re.IGNORECASE)

def _engine_allows_skipped_path(path_str: str, exe_path: str) -> bool:
    """Whether *path_str* is a folder this game's engine genuinely saves into.

    Only asked about a path the name-based skip list would otherwise throw
    away, so a "no" here changes nothing and a "yes" rescues a folder the
    engine really writes into. What counts is in core.game_engine, beside the
    table saying which EXTENSIONS an engine saves into — one place for "what
    does this engine save", rather than two.
    """
    if not exe_path:
        return False
    try:
        from core.engines.game_engine import detect_engine, saves_in_skipped_dir
        return saves_in_skipped_dir(detect_engine(exe_path=exe_path), path_str)
    except (OSError, ValueError):
        return False


def is_skipped_save_location(path_str: str, exe_path: str = "", depth: Optional[int] = None) -> bool:
    """True when *path_str* is in, or under, a folder the shared skip list names (game
    assets, engine mirrors such as Ren'Py's ``sync``, caches...) - unless this game's engine
    genuinely saves there (see _engine_allows_skipped_path).

    One answer for every route that proposes a save folder - the scans, live tracking, and the
    watcher's discoveries - so that a folder excluded from detection is excluded from all of
    them. *depth*, when given, looks only at that many of the path's last components: the
    watcher sees the file a game wrote, and the folders far above a save (the user's Desktop,
    a temp folder the game was unpacked into) say nothing about whether the folder it sits in
    is a save location."""
    if is_renpy_sync_mirror(path_str):
        return True
    try:
        parts = Path(path_str).parts
        if depth:
            parts = parts[-depth:]
        if not ({p.lower() for p in parts} & _SKIP_DIRS):
            return False
    except (OSError, ValueError):
        return False
    return not _engine_allows_skipped_path(path_str, exe_path or "")


def is_never_save_location(path_str: str) -> bool:
    """True when *path_str* is in, or under, a folder that is never a save location whatever
    the engine - each recognised by where it is, never by its name (see core.skip_dirs):

    - SaveSync's own data folder (backups, logs, cache, library). SaveSync names a game's backup
      folder after the game, so without this a backup written there reads as the game's own
      write and the folder is proposed in the save-confirmation panel.
    - Ren'Py's own ``sync`` mirror, ``<Ren'Py data folder>/<game>/sync``.
    - The kernel's virtual folders (/dev, /proc, /sys): /dev/shm holds the shared-memory file Wine and
      Proton keep open while a Windows game runs, which read as the game saving.
    - What Wine and Proton keep for themselves inside a prefix (registry files, update stamps, dosdevices,
      drive_c/windows).
    - The Steam client's own data (its interface's Chromium profile, caches, logs): written all the while a game runs.
    - Unity's own files in a game's data folder (`LocalLow/<company>/<game>`): player logs, Addressables catalogs, Analytics, the asset cache, crash
      reports, the I2 Localization cache.

    The narrow question the file watcher asks of every write: it has no engine exceptions and
    does not need to know the game, so it is cheap enough to run on each event."""
    return (is_own_data_path(path_str) or is_renpy_sync_mirror(path_str) or is_os_virtual_location(path_str)
            or is_wine_internal_path(path_str) or is_steam_client_data(path_str) or is_unity_runtime_data(path_str))


def _renpy_install_root(exe_dir: Path) -> Optional[Path]:
    """The root of a Ren'Py install (the folder with ``game/`` and ``renpy/`` in it) that the
    executable in *exe_dir* belongs to, or None. The executable sits at the install root, or a
    level or two down (``lib/<platform>/``), so the root is looked for upward."""
    base = exe_dir
    for _ in range(3):
        try:
            if (base / "game").is_dir() and (base / "renpy").is_dir():
                return base
        except OSError:
            return None
        if base.parent == base:
            break
        base = base.parent
    return None


def _renpy_install_save_dirs(exe_dir: Path) -> list[Path]:
    """Where Ren'Py writes beside the game: ``<install>/game/saves`` (or ``save``). Ren'Py puts
    a copy there AND one under Roaming/RenPy, and the Roaming one is found by name; this one
    is a fixed place."""
    root = _renpy_install_root(exe_dir)
    if root is None:
        return []
    game = root / "game"
    try:
        return [game / sub for sub in ("saves", "save") if (game / sub).is_dir()]
    except OSError:
        return []


def _engine_paths(exe_path: str, game_name: str, appid: Optional[str] = None,
                  extra_terms: Optional[list[str]] = None) -> list[tuple[int, str]]:
    """
    Returns (score, path) tuples for engine-specific known locations.
    Checked before generic scan.

    extra_terms: additional search terms (exe stem, folder name) to try
    alongside game_name when matching AppData subfolders.
    """
    if not exe_path:
        return []

    exe     = Path(exe_path)
    exe_dir = exe.parent
    game_slug = match_slug(game_name)
    results: list[tuple[int, str]] = []

    # All slugs to match against: display name + extra terms (exe stem etc.)
    all_slugs: list[str] = [game_slug] if game_slug else []
    for t_ in (extra_terms or []):
        s = match_slug(t_)
        if s and s not in all_slugs:
            all_slugs.append(s)

    # Extract appid number from launcher URL (e.g., steam://rungameid/730 -> 730)
    appid_code = None
    if appid:
        appid_code = re.sub(r'^.*?://', '', appid)
        appid_code = re.sub(r'^.*/', '', appid_code)

    # ── Ren'Py ────────────────────────────────────────────────────────────────
    # Local <exe_dir>/game/{saves,save} is handled by the filesystem scan via
    # _score_folder + SAVE_FOLDER_HINTS — no hardcoded path needed here.

    # Ren'Py backup saves in AppData/Roaming/RenPy/<GameFolder>/
    # Folder name often includes version suffix: "MyGameV2" etc.
    renpy_roots = _renpy_container_roots()
    for renpy_roaming in renpy_roots:
        if not renpy_roaming.exists():
            continue
        for child in sorted(renpy_roaming.iterdir()):
            if not child.is_dir():
                continue
            cslug = match_slug(child.name)
            # Match: any of our slugs starts the folder slug, or is
            # contained within it (handles version suffixes like v0.1.8)
            matched = False
            for slug in all_slugs:
                if not slug or slug_weight(slug) < 2:
                    continue
                if cslug == slug:              # exact
                    matched = True; break
                if cslug.startswith(slug):     # "solv018".startswith("sol")
                    matched = True; break
                if slug.startswith(cslug) and slug_weight(cslug) >= 2:
                    matched = True; break
                # Substring match: only for slugs ≥ 4 chars; shorter
                # slugs (e.g. "ps", "fs") match too many unrelated
                # Ren'Py folders via random 2-letter substrings.
                if slug_weight(slug) >= 4 and slug in cslug:
                    matched = True; break
            if matched:
                results.append((92, str(child)))

    # The copy beside the game. A known place like the Roaming one, so live tracking proposes
    # both in the same poll - they hold the same saves, in two locations - rather than this one
    # only after an open-file poll happens to catch a (very brief) write.
    for install_saves in _renpy_install_save_dirs(exe_dir):
        results.append((92, str(install_saves)))

    # ── RPGMaker VX Ace / MV / MZ ────────────────────────────────────────────
    # VX Ace: AppData/Roaming/<GameName>/
    # MV/MZ:  exe_dir/www/save/  or  AppData/Roaming/<company>/<game>/
    if _SYSTEM == "Windows":
        appdata = os.getenv("APPDATA", "")
        # A nameless game would make this "APPDATA / ''", which is APPDATA
        # itself — and it exists and is never empty, so the whole of Roaming
        # would be offered as one game's save folder. Same shape as the
        # LOCALAPPDATA guard below.
        if appdata and game_name:
            rpg_direct = Path(appdata) / game_name
            try:
                if rpg_direct.exists() and any(rpg_direct.iterdir()):
                    results.append((90, str(rpg_direct)))
            except (PermissionError, OSError):
                pass
            # Slug match in AppData/Roaming
            try:
                for child in Path(appdata).iterdir():
                    if not child.is_dir():
                        continue
                    cslug = match_slug(child.name)
                    # Anchored at the START, not merely contained. A folder
                    # that is the game's name plus something is a version or
                    # an edition of it — "MyGame v0.8", "MyGame_R18". A
                    # folder that merely ENDS with the name is usually a
                    # different game that happens to contain the word, and
                    # containment alone could not tell the two apart: a
                    # one-word title was claimed by any longer name ending in
                    # that word. The size ratio hid most of it for English
                    # simply because English names are long; a short name in
                    # any script went straight through.
                    if (game_slug and slug_weight(game_slug) >= 6
                            and (cslug.startswith(game_slug)
                                 or game_slug.startswith(cslug))
                            and len(cslug) <= len(game_slug) * 2):
                        if child != rpg_direct:
                            results.append((82, str(child)))
            except OSError:
                pass

    # RPGMaker MV/MZ local save folder
    for rp in [exe_dir / "www" / "save", exe_dir / "save", exe_dir / "SaveData"]:
        if rp.exists():
            results.append((92, str(rp)))

    # Single save files directly beside exe (old RPGMaker XP/VX/Ace without sub-folder)
    _SINGLE_FILE_EXTS = {".sav", ".save", ".rpgsave", ".lsd", ".rxdata", ".rvdata", ".rvdata2", ".rgssad", ".p"}
    try:
        singles = [f for f in exe_dir.iterdir() if f.is_file() and f.suffix.lower() in _SINGLE_FILE_EXTS]
    except (PermissionError, OSError):
        singles = []
    for sf in singles:
        results.append((85, str(sf)))   # return individual save files, not the entire exe_dir

    # ── Unity ─────────────────────────────────────────────────────────────────
    if _SYSTEM == "Windows":
        locallow = Path(os.getenv("USERPROFILE", str(Path.home()))) / "AppData" / "LocalLow"
        if locallow.exists():
            try:
                for company in locallow.iterdir():
                    if not company.is_dir(): continue
                    for game_dir2 in company.iterdir():
                        if not game_dir2.is_dir(): continue
                        dslug = match_slug(game_dir2.name)
                        
                        # STRONGER MATCHING: Require better similarity for Unity LocalLow paths
                        if game_slug:
                            # Exact match or very close match only
                            if game_slug == dslug:
                                results.append((88, str(game_dir2)))
                            elif len(dslug) >= len(game_slug) - 2 and len(dslug) <= len(game_slug) + 2:
                                # Only allow if there's substantial overlap
                                overlap = sum(1 for i, c in enumerate(game_slug) if i < len(dslug) and dslug[i] == c)
                                if overlap >= min(len(game_slug), len(dslug)) * 0.7:  # 70% overlap required
                                    results.append((85, str(game_dir2)))
            except OSError:
                pass

    # ── Godot / GameMaker ─────────────────────────────────────────────────────
    if _SYSTEM == "Windows":
        localappdata = os.getenv("LOCALAPPDATA", "")
        if localappdata:
            for child_name in [game_name, game_slug]:
                # A game whose name is entirely non-Latin — plenty of them —
                # slugs down to nothing, and "base / ''" is base itself. That
                # exists, so LOCALAPPDATA as a whole was offered as this
                # game's save folder, and taking it would have put every
                # program's data on the machine into one backup.
                if not child_name:
                    continue
                for base in [Path(localappdata), Path(localappdata) / "Godot" / "app_userdata"]:
                    candidate = base / child_name
                    if candidate.exists():
                        results.append((86, str(candidate)))

    # ── AliceSoft ────────────────────────────────────────────────────────────
    # Its System 3/4 games all share one container under Documents, each game
    # a folder of its own with a SaveData inside. The folder carries the
    # game's own title, which is not always the folder it was installed in, so
    # it is matched by slug the way the Ren'Py container is above.
    if _SYSTEM == "Windows" and game_slug and slug_weight(game_slug) >= 6:
        alice = Path(os.getenv("USERPROFILE", str(Path.home()))) / "Documents" / "AliceSoft"
        try:
            for child in alice.iterdir():
                if not child.is_dir():
                    continue
                cslug = match_slug(child.name)
                if not cslug or (game_slug not in cslug and cslug not in game_slug):
                    continue
                save_data = child / "SaveData"
                results.append((90, str(save_data if save_data.is_dir() else child)))
        except OSError:
            pass

    # ── Bakin ────────────────────────────────────────────────────────────────
    # Bakin keeps the runtime in data/ and the player's saves beside it, so
    # this one is under the install rather than the user's profile.
    # The tracked executable is the title's own launcher beside data/, or - when
    # the process monitor caught the player a launcher starts - bakinplayer.exe
    # inside data/ itself, where the saves are one level down, not two.
    bakin_saves = exe_dir / "data" / "savedata"
    if not bakin_saves.is_dir() and exe_dir.name.lower() == "data":
        bakin_saves = exe_dir / "savedata"
    if bakin_saves.is_dir():
        results.append((92, str(bakin_saves)))

    # ── TyranoScript ─────────────────────────────────────────────────────────
    # It saves into the install folder ITSELF, beside the executable, under
    # names built from the game's own prefix — <prefix>_sf.sav for the system
    # flags and <prefix>_tyrano_data.sav for the slots. Checked against a game
    # that had just been played, which is the only way to know this: an
    # unplayed TyranoScript install has no save anywhere.
    #
    # The loose-file scan further down would pick them up anyway, but only at
    # the score any .sav beside an executable gets. These are not any .sav —
    # the name is the engine's own convention — so they are worth saying so
    # about.
    from core.engines.game_engine import TYRANO, detect_engine as _detect
    engine_here = _detect(exe_path=exe_path)
    if engine_here == TYRANO:
        try:
            for child in exe_dir.iterdir():
                if child.is_file() and _TYRANO_SAVE_RE.search(child.name):
                    results.append((92, str(child)))
        except OSError:
            pass

    # ── Generic relative paths near exe ──────────────────────────────────────
    for rel, sc in [("saves", 72), ("save", 70), ("SaveData", 70),
                    ("savegame", 68), ("data/saves", 68), ("data", 55), ("user", 50)]:
        p = exe_dir / rel
        if p.exists() and p.is_dir():
            results.append((sc, str(p)))
    
    # Broader scan: any subfolder whose name contains save-related keywords
    # Catches variants like "savedata_zh", "saves_cloud", "savegame_backup", etc.
    _save_keywords = ["save", "savedata", "savegame", "userdata"]
    try:
        for child in exe_dir.iterdir():
            if not child.is_dir():
                continue
            cname = child.name.lower()
            if any(kw in cname for kw in _save_keywords):
                if str(child) not in [p for _, p in results]:
                    results.append((68, str(child)))
    except (PermissionError, OSError):
        pass

    # ── Appid-based paths (look for folders named like the appid) ────────────
    if appid_code:
        # Check near exe
        for rel in [appid_code, f"appid_{appid_code}"]:
            p = exe_dir / rel
            if p.exists() and p.is_dir():
                results.append((75, str(p)))
        
        # Check common launcher userdata paths (Steam, Epic, GOG, etc.)
        # These are typically in Program Files but also in user directories.
        # We use _get_launcher_install_paths from resolvers so that Steam
        # installations on non-C: drives (D:, E:, etc.) are also found.
        launcher_userdata_roots = []
        if _SYSTEM == "Windows":
            localappdata = os.getenv("LOCALAPPDATA", "")
            
            from core.resolvers import _get_launcher_install_paths
            launcher_paths = _get_launcher_install_paths()
            
            # Steam userdata paths from every detected Steam install
            for steam_path in launcher_paths.get("steam", []):
                userdata = Path(steam_path) / "userdata"
                if userdata.exists():
                    launcher_userdata_roots.append(userdata)
            
            # LocalAppData paths for all launchers
            if localappdata:
                for launcher in ["Steam", "Epic Games", "GOG Galaxy"]:
                    p = Path(localappdata) / launcher / "userdata"
                    if p.exists():
                        launcher_userdata_roots.append(p)
            
            # Epic/GOG userdata from their install directories
            for launcher_key in ["epic", "gog"]:
                for install_path in launcher_paths.get(launcher_key, []):
                    userdata = Path(install_path) / "userdata"
                    if userdata.exists() and userdata not in launcher_userdata_roots:
                        launcher_userdata_roots.append(userdata)
        elif _SYSTEM == "Linux":
            home = Path.home()
            launcher_userdata_roots = [
                home / ".steam" / "steam" / "userdata",
                home / ".local" / "share" / "Steam" / "userdata",
            ]
        elif _SYSTEM == "Darwin":
            home = Path.home()
            launcher_userdata_roots = [
                home / "Library" / "Application Support" / "Steam" / "userdata",
            ]
        
        for userdata_root in launcher_userdata_roots:
            if userdata_root.exists():
                try:
                    for user_folder in userdata_root.iterdir():
                        if not user_folder.is_dir(): continue
                        appid_folder = user_folder / appid_code
                        if appid_folder.exists():
                            remote = appid_folder / "remote"
                            if remote.exists():
                                results.append((90, str(remote)))
                            elif not any(part.lower() == "steam" for part in userdata_root.parts):
                                # (Steam's own app folder holds only its Cloud bookkeeping, remotecache.vdf: never proposed. Another launcher's may hold saves.)
                                results.append((85, str(appid_folder)))
                except OSError:
                    pass

    # One path, one score — its best. Several rules above can land on the same
    # folder or file (a TyranoScript save is claimed by name AND by being a
    # .sav beside the executable; an RPG Maker folder by its exact name AND by
    # slug), and the caller then runs its checks twice over to reach the same
    # answer it already had.
    # Matched without regard to case, because Windows is: "SaveData" reached
    # by one rule and "savedata" by another are one folder, not two.
    best: dict[str, tuple] = {}
    for score, p in results:
        key = p.lower() if _SYSTEM == "Windows" else p
        if score > best.get(key, (-1, ""))[0]:
            best[key] = (score, p)
    return list(best.values())


# ── Process open-file tracking ───────────────────────────────────────────────

# Extensions that are never save files even when opened by the game process
_NON_SAVE_EXTENSIONS = frozenset({
    '.exe', '.dll', '.so', '.dylib', '.pdb', '.lib', '.a', '.o',
    '.png', '.jpg', '.jpeg', '.webp', '.bmp', '.gif', '.tga', '.dds',
    '.mp3', '.ogg', '.wav', '.flac', '.m4a', '.opus',
    '.mp4', '.webm', '.avi', '.mkv', '.ogv',
    '.ttf', '.otf', '.woff', '.woff2',
    '.vert', '.frag', '.glsl', '.hlsl', '.spv',
    '.pak', '.bsa', '.ba2',      # game asset archives (never saves)
    '.log', '.txt',               # log / readme text files (separate from saves)
    # Detection-excluded formats (see constants.DETECTION_SKIP_EXTENSIONS)
    '.info', '.html', '.htm', '.dat', '.bin',
})


# Matches a filename as (prefix)(number)(suffix) -- used to recognise
# numbered save-slot siblings such as save1.dat / save2.dat or
# slot_03.sav / slot_07.sav, where only the digits differ.
_SAVE_SLOT_RE = re.compile(r'^(.*?)(\d+)(\D*)$')

# Chromium / NW.js / CEF keep a browser profile under a "User Data" folder
# (RPG Maker MV/MZ, Tyrano and other web-UI engines default to
# %LOCALAPPDATA%\<product>\User Data, or a bare %LOCALAPPDATA%\User Data
# when the app sets no product name).
#
# A game that persists saves in here writes them into a folder it names
# itself — e.g. ``User Data\Default\<game-title>\file1.rpgsave`` — which
# is kept by exclusion: nothing here matches any game title, the rule
# only knows the browser's own names. Everything the browser manages is
# dropped: its loose state files (Cookies, History, Local State,
# Preferences, …) which sit directly in the profile, its caches, and
# every LevelDB / web-platform store (Local Storage, Session Storage,
# IndexedDB, VideoDecodeStats, Service Worker, …) — none of which is ever
# a game's own save file, even for a game that uses the localStorage API.
_CHROMIUM_PROFILE_DIR = "user data"
# Profile subdirectories directly under "User Data": Default, Profile 1…,
# Guest Profile, System Profile. A loose file in one of these is browser
# state; a game makes its own subfolder below it.
_CHROMIUM_PROFILE_SUBDIRS = frozenset({
    "default", "guest profile", "system profile",
})
_CHROMIUM_PROFILE_RE = re.compile(r"^profile \d+$")
# Directory names the browser creates and owns, anywhere under the profile.
_CHROMIUM_MANAGED_DIRS = frozenset({
    # web-platform / per-origin storage
    "local storage", "session storage", "indexeddb", "databases",
    "file system", "shared dictionary", "cache storage", "service worker",
    "videodecodestats", "shared_proto_db", "quota",
    # caches
    "cache", "code cache", "gpucache", "shadercache", "grshadercache",
    "dawncache", "dawngraphitecache", "graphitedawncache", "dawnwebgpucache",
    "component_crx_cache", "extensions_crx_cache",
    # browser bookkeeping / telemetry / ML
    "crashpad", "crash reports", "blob_storage", "sessions", "thumbnails",
    "search logos", "web applications", "history provider cache",
    "network", "download service", "webrtc logs", "browsermetrics",
    "module info cache", "widevinecdm", "safe browsing", "sync data",
    "extension rules", "extension state", "extension scripts",
    "local extension settings", "sync extension settings",
    "managed extension settings", "platform notifications",  # i18n-ignore (process names to ignore, data)
    "feature engagement tracker", "site characteristics database",  # i18n-ignore (process names to ignore, data)
    "autofillstrikedatabase", "budgetdatabase", "segmentation_platform",
    "optimization_guide_hint_cache_store", "affiliation database",
    "optimization_guide_model_and_features_store",
    "data_reduction_proxy_leveldb", "persistentorigintrials",
    "attributionreporting", "commerce_subscription_db",
    # Crash/stability metrics — real, confirmed live: a game's own
    # "User Data/Stability" folder passed straight through this check and
    # still showed up as a save candidate for exactly that reason.
    "stability", "subresource filter", "ssl error assistant",
    "variations seed", "pnacl",
})


def _looks_like_leveldb(d: Path) -> bool:
    """A directory that is a LevelDB store (Chromium storage backend) — its
    contents are opaque key/value pages, never a game's own save file."""
    try:
        return (d / "CURRENT").is_file() and any(d.glob("MANIFEST-*"))
    except OSError:
        return False


def _is_chromium_managed(fp: Path) -> bool:
    """True when *fp* is a file the browser owns inside a "User Data"
    profile — as opposed to something a game wrote into its own subfolder
    there. Assumes the caller already knows "user data" is in the path."""
    parts = [p.lower() for p in fp.parts]
    try:
        i = len(parts) - 1 - parts[::-1].index(_CHROMIUM_PROFILE_DIR)
    except ValueError:
        return False
    dirs = parts[i + 1:-1]          # directory components below "User Data"
    if dirs and (dirs[0] in _CHROMIUM_PROFILE_SUBDIRS
                 or _CHROMIUM_PROFILE_RE.match(dirs[0])):
        dirs = dirs[1:]             # step past the profile dir
    if not dirs:
        return True                # loose file at "User Data" / profile root
    if set(dirs) & _CHROMIUM_MANAGED_DIRS:
        return True
    return _looks_like_leveldb(fp.parent)


def _looks_like_save_sibling(name_a: str, name_b: str) -> bool:
    """True if *name_b* is the same save-slot family as *name_a* -- identical
    prefix and suffix text, with only the numeric slot differing (so
    save2.dat recently written pulls in save1.dat even though the latter
    wasn't touched this session, but leaves unrelated files like
    settings.ini or readme.txt alone).
    """
    if name_a == name_b:
        return False
    ma = _SAVE_SLOT_RE.match(name_a)
    mb = _SAVE_SLOT_RE.match(name_b)
    if not ma or not mb:
        return False
    return ma.group(1) == mb.group(1) and ma.group(3) == mb.group(3)


def _dir_has_recent_activity(path_str: str, since_ts: float, slack: float = 2.0,
                              max_entries_scanned: int = 300) -> bool:
    """Cheap freshness check for a candidate save location: True if the
    directory itself, anything directly inside it, or any file ONE level
    deeper has an mtime at/after *since_ts*. Bounded (max_entries_scanned)
    and never deeper than one nested level — this runs on every
    live-tracking poll tick, so it must stay fast. The one-level descent
    matters for engines that nest saves in a subfolder (e.g. Ren'Py's
    Roaming/RenPy/<game>/saves): an in-place overwrite down there never
    bumps the <game> folder's own mtime, so a direct-children-only check
    missed those saves entirely.

    Used to validate engine-known-location candidates (e.g. Ren'Py's
    Roaming saves folder) during live tracking, where relying solely on a
    momentary open-file-handle snapshot (_live_save_paths) misses games
    that do fast atomic (open-write-close) saves between poll ticks — the
    write completes and the handle closes well within a single polling
    interval, so the snapshot approach can see nothing even though the
    save genuinely just happened. Checking the filesystem's own mtime
    instead catches this regardless of how briefly the file was open.
    """
    try:
        p = Path(path_str)
        if p.is_file():
            return p.stat().st_mtime >= since_ts - slack
        if not p.is_dir():
            return False
        try:
            if p.stat().st_mtime >= since_ts - slack:
                return True
        except OSError:
            pass
        count = 0
        for child in p.iterdir():
            count += 1
            if count > max_entries_scanned:
                break
            try:
                # A fresh mtime counts for files AND subdirs: a subdir's own
                # mtime bumps on create/rename inside it (atomic-save pattern).
                if child.stat().st_mtime >= since_ts - slack:
                    return True
                if child.is_dir():
                    # One bounded level deeper for in-place overwrites that
                    # leave the subdir's mtime untouched.
                    for sub in child.iterdir():
                        count += 1
                        if count > max_entries_scanned:
                            break
                        try:
                            if sub.is_file() and sub.stat().st_mtime >= since_ts - slack:
                                return True
                        except OSError:
                            continue
            except OSError:
                continue
        return False
    except OSError:
        return False


# ── Fast open-files path (Windows) ───────────────────────────────────────
# psutil's Process.open_files() on Windows enumerates the whole-system
# handle table (100k+ entries) to find one process's handles, and holds
# the GIL for the entire call — 85-370ms measured, worse on some handle
# types. The live-tracking loop pays that once a minute for a whole play
# session; on the measured repro a single-process game with 33 open files
# cost 450-550ms per poll and hitched the game.
#
# core.win_open_files does the same job from the target process's handle
# table alone (NtQueryInformationProcess) and never holds the GIL — 2-10ms
# typical. It's Windows-only and best-effort, so psutil stays the fallback
# and, for the first few polls of each new pid, runs alongside it as a
# cross-check: a missed save directory is silent until a save is lost, so
# the swap logs its parity before anything relies on it.
#
# The cross-check runs on a DETACHED thread, never on the poll's critical
# path: psutil's open_files() can take 1s+ on a game holding ~1000 handles
# (measured), which is exactly the cost this change removes — feeding it
# back into the poll, even briefly at launch, would defeat the point. The
# poll returns the fast result immediately; the comparison just logs
# whenever it finishes. One check per pid: the handle set is largest and
# most active right after launch, so a first-poll match is the signal that
# matters, and each check still costs one ~1s psutil call (off-thread).
#
# OFF by default since a real game's logs: "off the critical path" is not off the GUI. psutil holds the GIL for the whole call, so a
# detached thread freezes the entire process, the GUI included, for as long as the call lasts - 1 s on a small game, and 8 s to 38 s
# (log: "no tick for 38s", the freeze ending the instant the [DIAG] line was written) on a game with a tree of processes and
# hundreds of pipe handles. Meanwhile the tracking notice could not be clicked or painted, the hotkey did nothing, and a window
# shown in that time stayed empty and still took the mouse. Parity was logged on many games (identical sets; the only differences
# were language-pack .mui files) - that is the check this was for. Set SAVESYNC_VERIFY_OPEN_FILES=1 to run it again.
try:
    _OPEN_FILES_VERIFY_POLLS = int(os.environ.get("SAVESYNC_VERIFY_OPEN_FILES", "0") or 0)
except ValueError:
    _OPEN_FILES_VERIFY_POLLS = 0
_open_files_verify_lock = _threading.Lock()
_open_files_verify_counts: dict = {}


def _spawn_open_files_verify(pid: int, poll: int, fast_paths: set) -> None:
    """Compare psutil's open_files() against the fast path's result off the
    critical path and log the difference. Best-effort; a slow or failing
    psutil call only delays/skips a log line."""
    def _run():
        # let the poll that spawned us finish first — psutil.open_files()
        # holds the GIL for ~1s and we don't want that landing on top of
        # the poll's own tail work.
        time.sleep(2.0)
        try:
            import psutil
            ref = {f.path for f in psutil.Process(pid).open_files()}
        except Exception as e:
            logger.info("[DIAG] fast open_files pid=%s poll=%d: psutil "
                        "cross-check unavailable (%s) — trusting fast path",
                        pid, poll, type(e).__name__)
            return
        missing, extra = ref - fast_paths, fast_paths - ref
        if missing or extra:
            logger.warning(
                "[DIAG] fast open_files pid=%s poll=%d: MISMATCH vs psutil "
                "— missing=%s extra=%s", pid, poll,
                sorted(missing), sorted(extra))
        else:
            logger.info("[DIAG] fast open_files pid=%s poll=%d: parity %d/%d",
                        pid, poll, len(fast_paths), len(ref))

    _threading.Thread(target=_run, daemon=True,
                      name="open-files-verify").start()


def _open_files_for_pid(proc_obj):
    """``(pid, [win_open_files.popenfile, ...])`` — fast path, psutil
    fallback handled by the caller. Fires a detached psutil cross-check for
    the first ``_OPEN_FILES_VERIFY_POLLS`` observations of each pid."""
    pid = proc_obj.pid
    if not win_open_files.AVAILABLE:
        return pid, proc_obj.open_files()

    fast = win_open_files.open_files(pid)   # may raise -> caller falls back

    with _open_files_verify_lock:
        n = _open_files_verify_counts.get(pid, 0)
        if n < _OPEN_FILES_VERIFY_POLLS:
            _open_files_verify_counts[pid] = n + 1
            _spawn_open_files_verify(pid, n + 1, {f.path for f in fast})
        if len(_open_files_verify_counts) > 256:
            _open_files_verify_counts.clear()

    return pid, fast


def _live_save_paths(pid: int) -> list[str]:
    """Track save-file directories by following the game's process tree,
    narrowed to files with actual *write* evidence since launch.

    Strategy: collect every file that the game process **and all its
    children** currently have open (ancestry -- not file names, extensions,
    or timestamps -- is what proves a file belongs to the game; this is
    accurate even for generically-named saves in unexpected directories),
    then keep only the ones whose mtime shows they were modified or created
    *during this session* (at/after the process's own start time). A file
    merely opened for reading -- a texture, a shader cache, a config the
    game loaded at boot -- has an old mtime and is correctly excluded, which
    is what previously caused nearly the whole game folder to be swept in:
    any directory containing *any* opened file qualified, write or not.

    For every file that does qualify, same-folder "sibling" files matching
    the same save-slot naming pattern (save2.dat just written -> save1.dat)
    are pulled in too, even though their own mtime is old -- they're
    unmistakably part of the same save set, just not the active slot.

    Returns a list of directory paths that contain at least one file with
    write evidence this session (or a same-pattern sibling of one).
    """
    try:
        import psutil
        proc = psutil.Process(pid)
    except Exception as e:
        logger.debug(f"Live tracking: cannot attach to PID {pid}: {e}")
        return []

    _t_start = time.time()   # [DIAG]

    # Collect the full process tree: game process + all descendants
    try:
        all_procs = [proc] + proc.children(recursive=True)
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        all_procs = [proc]

    _t_tree = time.time()   # [DIAG]

    # Filter out known Chromium/Electron/NW.js sandboxed child process
    # types before they're ever considered for open_files(). Chromium's
    # own multi-process architecture tags every child with an explicit
    # --type= flag on its command line (gpu-process, renderer, utility,
    # zygote, crashpad-handler, ...) — the main/browser process has none.
    # In Chromium's security model, sandboxed children don't do direct
    # file I/O; it's proxied through the main process via IPC. So these
    # are essentially never going to hold a save-file handle, and walking
    # them just to find that out is exactly the cost this is meant to
    # avoid. The root process (all_procs[0], the pid we were actually
    # asked about) is always kept regardless of its own cmdline.
    if len(all_procs) > 1:
        _root = all_procs[0]
        _pre_filter_count = len(all_procs)   # [DIAG]
        _kept = [_root]
        for _p in all_procs[1:]:
            try:
                _cmdline = " ".join(_p.cmdline())
            except (psutil.NoSuchProcess, psutil.AccessDenied, Exception):
                _kept.append(_p)   # can't tell — keep it, safer to over-include than miss a real save writer
                continue
            if "--type=" in _cmdline:
                continue   # sandboxed Chromium/Electron/NW.js child — skip
            _kept.append(_p)
        all_procs = _kept
    else:
        _pre_filter_count = len(all_procs)   # [DIAG]

    _t_procfilter = time.time()   # [DIAG]

    exe_lower = ""
    exe_dir: Optional[Path] = None
    try:
        exe_lower = proc.exe().lower()
        exe_dir = Path(proc.exe()).parent
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        pass

    # Reference point for "recent": when the game itself started. Anything
    # written at/after this is evidence of an active save this session;
    # anything older is pre-existing data the player didn't just touch.
    try:
        launch_ts = proc.create_time()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        launch_ts = 0.0
    _MTIME_SLACK_S = 2.0  # filesystem/clock granularity safety margin

    written_files: set[Path] = set()

    # Enumerating a process's open files is the heavy part of this scan.
    # On Windows core.win_open_files does it from the target process's own
    # handle table without holding the GIL (2-10ms typical); psutil's
    # open_files() walks the whole-system handle table and holds the GIL
    # for the entire call (85-370ms measured, worse on some handle types)
    # and is kept only as the fallback. Either way a
    # Chromium/NW.js/Electron game's GPU and renderer children hold dozens
    # of handles each, so every process in the tree is enumerated
    # concurrently below: wall time is close to the SLOWEST single
    # process, not the sum, and nothing is skipped or discarded.
    import concurrent.futures

    def _open_files_safe(proc_obj):
        try:
            return _open_files_for_pid(proc_obj)
        except Exception as e:
            # Fast path unavailable or it raised (elevated game, race on
            # exit, unexpected ctypes failure). Fall back to psutil, which
            # sometimes has access the fast path doesn't — and if that
            # also fails, this process just contributes no fds this poll.
            # psutil holds the GIL for the whole call, which freezes the GUI for as long as it lasts (tens of seconds on a
            # process with hundreds of handles - see _OPEN_FILES_VERIFY_POLLS): only for a process with few handles.
            try:
                if win_open_files.AVAILABLE and proc_obj.num_handles() > 300:
                    return proc_obj.pid, []
            except Exception:
                pass
            try:
                return proc_obj.pid, proc_obj.open_files()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                return proc_obj.pid, []
            except Exception:
                logger.debug("open_files failed for pid=%s: %r",
                             proc_obj.pid, e)
                return proc_obj.pid, []

    open_fds_by_pid: dict[int, list] = {}
    ex = concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(all_procs)))
    futures = {ex.submit(_open_files_safe, p): p for p in all_procs}
    # Generous last-resort safety net — NOT a normal-path bound.
    # Parallelizing already solves "many processes = long wait"; this
    # only guards the documented worst case of a single handle the
    # kernel is genuinely stuck on, which running concurrently doesn't
    # fix by itself. Sized well beyond anything a legitimately busy
    # process should need, so it should essentially never trigger —
    # and if it does, only THAT process's data is missing, not the
    # whole tree's.
    _SAFETY_NET_S = 8.0
    done, not_done = concurrent.futures.wait(futures, timeout=_SAFETY_NET_S)
    for fut in done:
        proc_pid, open_fds = fut.result()
        open_fds_by_pid[proc_pid] = open_fds
    if not_done:
        stuck_pids = [futures[f].pid for f in not_done]
        logger.warning(f"Live tracking: {len(not_done)} process(es) "
                      f"{stuck_pids} did not finish open_files() within "
                      f"{_SAFETY_NET_S}s — proceeding without just "
                      f"those, not the whole tree; this should be rare")
    # No 'with' block: that would call shutdown(wait=True) on exit and
    # block for however long the straggler actually takes — the exact
    # thing the timeout above was supposed to prevent. Detach instead:
    # let it finish in the background, its result simply goes unused.
    ex.shutdown(wait=False)

    _t_enum = time.time()   # [DIAG]
    _total_fds = sum(len(v) for v in open_fds_by_pid.values())   # [DIAG]
    try:                                                          # [DIAG]
        # num_handles() is Windows-only; num_fds() is its Unix counterpart
        _total_handles = sum(
            (getattr(pp, "num_handles", None) or pp.num_fds)()
            for pp in all_procs
        )
    except Exception:
        _total_handles = -1

    for p in all_procs:
        open_fds = open_fds_by_pid.get(p.pid, [])

        for f in open_fds:
            fpath = f.path
            if not fpath:
                continue

            # Skip the game exe itself
            if exe_lower and fpath.lower() == exe_lower:
                continue

            fp = Path(fpath)

            # Skip known non-save extensions (assets, libraries, logs...)
            if fp.suffix.lower() in _NON_SAVE_EXTENSIONS:
                continue

            # Skip files whose stem is always noise regardless of extension
            # (e.g. a "log" file written as log.dat or with no extension) —
            # the shared exclusion the backup/watcher/detector paths already use.
            if fp.stem.lower() in SKIP_FILENAME_STEMS:
                continue

            # Skip known system / engine directories
            f_parts = {part.lower() for part in fp.parts}
            if f_parts & _SKIP_DIRS:
                continue
            # Ren'Py's own mirror of its save folder, and SaveSync's own data
            # folder (backups, cache, logs) - both by place, not by name
            if is_never_save_location(fp):
                continue

            # Chromium/NW.js/CEF player-profile tree: keep a game's own
            # subfolder (Default\<GameName>\*.rpgsave), drop everything the
            # browser manages — its loose state files, caches, and every
            # LevelDB store (Local Storage, VideoDecodeStats, …).
            if _CHROMIUM_PROFILE_DIR in f_parts and _is_chromium_managed(fp):
                continue

            # Ren'Py ships its own interpreter/common-code in a "renpy"
            # folder sitting right next to the game's exe — never saves.
            # This is intentionally NOT a name-based/global skip (unlike
            # _SKIP_DIRS above): the real save location Ren'Py itself
            # writes to is the OS profile's Roaming/AppData folder, which
            # is *also* named "renpy"/"RenPy" and must never be excluded.
            # Checking "is this file under the game's own exe_dir" is what
            # correctly tells the two apart.
            if exe_dir is not None and "renpy" in f_parts:
                try:
                    fp.relative_to(exe_dir)
                    continue   # under exe_dir -> the bundled interpreter, skip
                except ValueError:
                    pass       # not under exe_dir -> e.g. the real Roaming save folder, keep

            # Skip obvious Windows/Linux system prefixes
            fpath_l = fpath.lower().replace('\\', '/')
            if any(sys_p in fpath_l for sys_p in (
                '/windows/', '/system32/', '/program files/',
                '/program files (x86)/', '/windowsapps/',
            )):
                continue

            # An open handle alone doesn't say whether the process is
            # reading (assets, configs -- opened constantly, never saves)
            # or writing (saves). The filesystem timestamp does: only a
            # file actually modified/created since the game launched counts
            # as save evidence.
            try:
                if fp.stat().st_mtime < launch_ts - _MTIME_SLACK_S:
                    continue
            except OSError:
                continue

            written_files.add(fp)
            logger.debug(
                f"Live tracking [pid={p.pid} {p.name()!r}]: write evidence -> {fp}"
            )

    _t_filter = time.time()   # [DIAG]
    try:
        _pid_set = ",".join(f"{p.pid}:{p.name()}" for p in all_procs)   # [DIAG]
    except Exception:
        _pid_set = ",".join(str(p.pid) for p in all_procs)   # [DIAG]
    # Per-call timing breakdown — this runs every live-tracking poll (every
    # 60s, backing off to 5 min once a path is confirmed), so at INFO it
    # narrated the same "still here, still fine" numbers for the length of
    # every session. Debug: still there for the one time this timing
    # actually needs to be read.
    logger.debug(f"[DIAG] _live_save_paths pid={pid}: "
                f"tree={( _t_tree-_t_start)*1000:.0f}ms ({_pre_filter_count} procs found) | "
                f"cmdline_filter={(_t_procfilter-_t_tree)*1000:.0f}ms "
                f"({len(all_procs)} procs kept: {_pid_set}) | "
                f"enum={(_t_enum-_t_procfilter)*1000:.0f}ms ({_total_fds} total fds, "
                f"{_total_handles} handles) | "
                f"filter+stat={(_t_filter-_t_enum)*1000:.0f}ms | "
                f"total={(_t_filter-_t_start)*1000:.0f}ms")

    if not written_files:
        return []

    # Pull in same-folder, same-naming-pattern siblings of every file with
    # write evidence (save2.dat written -> save1.dat joins it), without
    # sweeping in unrelated files that merely live in the same directory.
    all_files: set[Path] = set(written_files)
    dirs_with_evidence = {f.parent for f in written_files}
    for d in dirs_with_evidence:
        try:
            siblings = [c for c in d.iterdir() if c.is_file()]
        except OSError:
            continue
        written_here = [f for f in written_files if f.parent == d]
        for sib in siblings:
            if sib in all_files:
                continue
            if any(_looks_like_save_sibling(w.name, sib.name) for w in written_here):
                all_files.add(sib)
                logger.debug(f"Live tracking: sibling match -> {sib}")

    # Folder entries for dedicated save dirs; per-FILE entries when the
    # written files sit in an install/root folder (the dir contains a game
    # program, or is the game exe's own dir) — backing up the whole install
    # folder for a couple of Save*.rxdata beside the exe is exactly the
    # "spread" this avoids. Program detection is platform-aware: on Unix the
    # binary is usually extension-less, so an ".exe" test would never fire
    # and every Linux install root fell through to the whole-folder branch.
    from core.resolvers import is_program_binary
    result_set: set[str] = set()
    for d in {f.parent for f in all_files}:
        is_install_root = (exe_dir is not None and d == exe_dir)
        if not is_install_root:
            try:
                is_install_root = any(
                    c.is_file() and is_program_binary(c) for c in d.iterdir()
                )
            except OSError:
                is_install_root = False
        if is_install_root:
            for f in all_files:
                if f.parent == d:
                    result_set.add(str(f))
        else:
            result_set.add(str(d))
    result = list(result_set)
    logger.info(
        f"Live tracking: {len(result)} save entrie(s) / {len(all_files)} file(s) "
        f"with write evidence from PID {pid} (tree: {len(all_procs)} process(es))"
    )
    return result


# ── Platform watch roots ──────────────────────────────────────────────────────

# ── Wine / Proton prefixes (Linux, and Wine on macOS) ────────────────────────
# A Windows game running under Proton or Wine writes exactly where it would on
# Windows — only the whole C: drive is a folder inside a "prefix". So the saves
# are not in any XDG location: they are under
# <prefix>/drive_c/users/<user>/AppData/... and the existing Windows-shaped
# heuristics find them unchanged, once pointed at the right root.
#
# Only the USER directory of each prefix is offered as a root, never the prefix
# itself: the rest of it is a synthetic Windows install (windows/, Program
# Files, the registry hives) that holds no player data and would multiply the
# scan cost by the size of a Windows tree, per game.

def _steam_library_roots() -> list[Path]:
    """Every Steam library on this machine, from libraryfolders.vdf.

    Games are routinely installed on a second drive, and their Proton prefix
    lives beside them — looking only under ~/.steam would miss those.
    """
    roots: list[Path] = []
    seen: set[str] = set()
    home = Path.home()
    candidates = [
        home / ".steam" / "steam",
        home / ".local" / "share" / "Steam",
        home / ".var" / "app" / "com.valvesoftware.Steam" / ".local" / "share" / "Steam",
        home / "Library" / "Application Support" / "Steam",
    ]
    for base in candidates:
        if not base.exists():
            continue
        if str(base) not in seen:
            seen.add(str(base))
            roots.append(base)
        vdf = base / "steamapps" / "libraryfolders.vdf"
        if not vdf.exists():
            continue
        try:
            text = vdf.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        # The file is Valve's KeyValues format; every library appears as a
        # "path" entry. Matching that one key avoids depending on a parser
        # for a format whose surrounding shape has changed between clients.
        for m in re.finditer(r'"path"\s*"([^"]+)"', text):
            p = Path(m.group(1))
            if p.exists() and str(p) not in seen:
                seen.add(str(p))
                roots.append(p)
    return roots


# The save-bearing folders inside a prefix user directory. This mirrors the
# Windows side of WATCH_PATHS_TEMPLATES on purpose: the scanner walks a bounded
# number of levels below each root it is given, so handing it the user
# directory instead of these leaves the real save folders out of reach — the
# depth budget is spent crossing AppData/LocalLow/<publisher> before the game's
# own folder is ever reached.
_PREFIX_SAVE_SUBDIRS = (
    "AppData/Roaming",          # {APPDATA}
    "AppData/Local",            # {LOCALAPPDATA}
    "AppData/LocalLow",
    "Documents",
    "Documents/My Games",  # i18n-ignore (folder names, data)
    "Documents/Electronic Arts",  # i18n-ignore (folder names, data)
    "Documents/Rockstar Games",  # i18n-ignore (folder names, data)
    "Saved Games",
)


def _prefix_user_dirs(prefix: Path) -> list[Path]:
    """Save-bearing directories inside a Wine/Proton prefix."""
    users = prefix / "drive_c" / "users"
    if not users.is_dir():
        users = resolve_case_insensitive(users)
        if not users.is_dir():
            return []
    out = []
    try:
        for d in users.iterdir():
            # "Public" holds shared shell folders, not player data.
            if not d.is_dir() or d.name.lower() == "public":
                continue
            for rel in _PREFIX_SAVE_SUBDIRS:
                p = resolve_case_insensitive(d.joinpath(*rel.split("/")))
                if p.is_dir() and p not in out:
                    out.append(p)
    except OSError:
        pass
    return out



# Without an appid every prefix on the machine is a candidate, and a library
# can hold hundreds — each one walked several levels deep, for every search
# term. Only the most recently written prefixes are kept: a prefix's mtime
# moves when the game runs, so this is "what has actually been played".
_MAX_SCANNED_PREFIXES = 16


def _recent_dirs(dirs: list[Path], limit: int = _MAX_SCANNED_PREFIXES) -> list[Path]:
    """The *limit* most recently modified directories, newest first."""
    if len(dirs) <= limit:
        return dirs
    def when(p: Path) -> float:
        try:
            return p.stat().st_mtime
        except OSError:
            return 0.0
    return sorted(dirs, key=when, reverse=True)[:limit]


def _proton_prefix_dirs(appid: str = "") -> list[Path]:
    """User directories of Proton prefixes.

    With *appid* known this goes straight to that game's prefix — one stat
    instead of walking every prefix on the machine, which matters because a
    Steam library can hold hundreds.
    """
    out: list[Path] = []
    for lib in _steam_library_roots():
        compat = lib / "steamapps" / "compatdata"
        if not compat.is_dir():
            continue
        if appid:
            out.extend(_prefix_user_dirs(compat / str(appid) / "pfx"))
            continue
        try:
            entries = [e for e in compat.iterdir() if e.is_dir()]
        except OSError:
            continue
        for entry in _recent_dirs(entries):
            out.extend(_prefix_user_dirs(entry / "pfx"))
    return out


def _wine_prefix_dirs() -> list[Path]:
    """User directories of plain Wine prefixes and the common managers."""
    home = Path.home()
    out: list[Path] = []
    explicit = os.getenv("WINEPREFIX", "")
    if explicit:
        out.extend(_prefix_user_dirs(Path(explicit)))
    out.extend(_prefix_user_dirs(home / ".wine"))
    # Managers keep one prefix per game under a predictable parent. The cap
    # applies to the union, not to each parent: capping per parent would let
    # five populated managers through at five times the intended ceiling.
    managed: list[Path] = []
    for parent in (home / ".local" / "share" / "bottles" / "bottles",
                   home / "Games" / "Heroic" / "Prefixes",
                   home / ".config" / "heroic" / "tools" / "wine",
                   home / ".local" / "share" / "lutris" / "runners" / "winesteam" / "prefix",
                   home / "Games" / "umu",                  # umu-launcher's own default: ~/Games/umu/<game id>
                   home / "Games"):
        if not parent.is_dir():
            continue
        try:
            managed.extend(e for e in parent.iterdir() if e.is_dir())
        except OSError:
            continue
    for entry in _recent_dirs(managed):
        out.extend(_prefix_user_dirs(entry) or _prefix_user_dirs(entry / "pfx"))      # (a Proton-style folder keeps the prefix in pfx/)
    return out


def game_prefix_dirs(pid: int = 0, exe_path: str = "") -> list[Path]:
    """The save-bearing directories of THE Wine/Proton prefix one game runs in, wherever the player put it.

    Players keep prefixes anywhere (umu, Lutris, Bottles, Heroic, a hand-made WINEPREFIX, a Steam library on another disk), and a list of known
    places will always miss one. The game itself knows: Wine and Proton both set WINEPREFIX - and Proton STEAM_COMPAT_DATA_PATH - in the
    environment of the whole process tree, and an exe that sits inside a prefix names it by its path. Empty on Windows, or when nothing says
    this game runs in a prefix.
    """
    if _SYSTEM == "Windows":
        return []
    candidates: list[Path] = []
    if pid:
        try:
            import psutil
            proc = psutil.Process(int(pid))
            for p in [proc] + proc.children(recursive=True):
                try:
                    env = p.environ()
                except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
                    continue
                for key in ("WINEPREFIX", "STEAM_COMPAT_DATA_PATH"):
                    if env.get(key):
                        candidates.append(Path(env[key]))
        except Exception as e:
            logger.debug(f"Could not read the prefix of process {pid}: {e}")
    if exe_path:
        try:
            from core.resolvers import wine_prefix_for
            inside = wine_prefix_for(exe_path)
            if inside:
                candidates.append(Path(inside))
        except Exception as e:
            logger.debug(f"Could not tell whether {exe_path!r} is inside a prefix: {e}")
    out: list[Path] = []
    seen: set[str] = set()
    for c in candidates:
        key = str(c)
        if key in seen:
            continue
        seen.add(key)
        # the prefix itself (<c>/drive_c), or a Proton compat folder that keeps it in pfx/
        dirs = _prefix_user_dirs(c) or _prefix_user_dirs(c / "pfx")
        for d in dirs:
            if d not in out:
                out.append(d)
    return out


def compat_prefix_roots(appid: str = "", pid: int = 0, exe_path: str = "", own_only: bool = False) -> list[Path]:
    """Save roots inside Wine/Proton prefixes. Empty on Windows.

    With *appid* this answers one question only — "where does THIS Steam game
    save under Proton" — and leaves the standalone Wine prefixes out: they
    belong to other games, and the caller adds them anyway through the
    no-appid call that builds the general watch list.

    *pid* / *exe_path*: the same question for a game that has no appid (umu, Lutris, Bottles, a hand-made prefix): its own prefix is read from the
    running process or from where its exe sits (game_prefix_dirs), wherever it is. *own_only*: never the general list of every prefix.
    """
    if _SYSTEM == "Windows":
        return []
    try:
        own = game_prefix_dirs(pid, exe_path) if (pid or exe_path) else []
        found = own + _proton_prefix_dirs(appid)
        if not appid and not own and not own_only:
            found += _wine_prefix_dirs()
    except Exception as e:
        logger.debug(f"Wine/Proton prefix lookup failed: {e}")
        return []
    out, seen = [], set()
    for p in found:
        key = str(p).lower()
        if key not in seen:
            seen.add(key)
            out.append(p)
    if out:
        logger.debug(f"Wine/Proton save roots: {len(out)}"
                     + (f" (appid {appid})" if appid else ""))
    return out


def _resolve_watch_paths(config=None) -> list[Path]:
    paths: list[Path] = []
    if config is None:
        config = get_config()
    if _SYSTEM == "Windows":
        env = {
            "APPDATA":      os.getenv("APPDATA", ""),
            "LOCALAPPDATA": os.getenv("LOCALAPPDATA", ""),
            "USERPROFILE":  os.getenv("USERPROFILE", str(Path.home())),
        }
        templates = list(WATCH_PATHS_TEMPLATES)
        for extra in config.get("extra_watch_paths", []):
            templates.append(extra)
        for tmpl in templates:
            resolved = tmpl
            for k, v in env.items():
                resolved = resolved.replace(f"{{{k}}}", v)
            p = Path(resolved)
            if p.exists():
                paths.append(p)
    elif _SYSTEM == "Darwin":
        home = Path.home()
        for d in [home/"Library"/"Application Support", home/"Library"/"Preferences",
                  home/"Documents", home/"Saved Games"]:
            if d.exists(): paths.append(d)
    else:
        home = Path.home()
        xdg_data = Path(os.getenv("XDG_DATA_HOME", str(home/".local"/"share")))
        xdg_cfg  = Path(os.getenv("XDG_CONFIG_HOME", str(home/".config")))
        for d in [xdg_data, xdg_cfg, home/".steam"/"steam"/"userdata",
                  home/"snap", home/".var"/"app",
                  # NATIVE Linux builds, which the XDG roots above do not
                  # all reach. Ren'Py is the one that matters most here:
                  # on Linux it writes to ~/.renpy, outside XDG entirely,
                  # and a library of visual novels would have had none of
                  # its saves found. Steam's newer layout puts userdata
                  # under ~/.local/share/Steam rather than ~/.steam, and
                  # plenty of native ports still use ~/Documents.
                  home/".renpy",
                  xdg_data/"Steam"/"userdata",
                  home/"Documents"]:
            if d.exists(): paths.append(d)
        # Windows games under Proton/Wine save inside their prefix, which no
        # XDG path covers. Without an appid here every prefix is offered; the
        # detector narrows to the game's own when it knows it.
        paths.extend(compat_prefix_roots())
    for extra in config.get("extra_watch_paths", []):
        p = Path(extra)
        if _SYSTEM != "Windows" and p.exists() and p not in paths:
            paths.append(p)
    return paths


# ── Registry detection (Windows only) ────────────────────────────────────────

def _registry_save_paths(game_name: str, hkcu_only: bool = False) -> list[str]:
    """
    Enhanced registry detection that looks for specific game entries
    rather than broad substring matches.

    NOTE: this extracts FOLDER PATHS stored as string values under a key
    whose name matches the game — it does not (and cannot) surface saves
    kept purely inside registry values (e.g. Unity PlayerPrefs binaries):
    the backup engine is file-based.

    hkcu_only skips the HKLM sweep — used by the live-tracking poll, where
    a full HKLM\\Software walk every cycle would be far too heavy.
    """
    if _SYSTEM != "Windows":
        return []
    try:
        import winreg
    except ImportError:
        return []
    
    slug = match_slug(game_name)
    found: list[str] = []
    # Hoisted: same config read every EnumValue otherwise. 'user' restores
    # this check's original word list exactly — see the matching comment
    # in _is_valid_save_context for why it's added here rather than folded
    # into the shared effective_save_hints() list itself.
    _hints = (*effective_save_hints(), 'user')

    def _scan_key(hkey, sub_key: str, depth: int = 0):
        if depth > 3:  # Limit depth to avoid scanning too deep
            return
        try:
            with winreg.OpenKey(hkey, sub_key, 0, winreg.KEY_READ) as key:
                key_name = sub_key.split("\\")[-1].lower()
                key_slug = match_slug(key_name)
                
                # STRICTER MATCHING: Require stronger similarity for registry keys
                if slug and slug_weight(slug) >= 4:
                    # Exact match or very close match
                    if slug == key_slug:
                        # Check values for save paths
                        idx = 0
                        while True:
                            try:
                                vname, vdata, vtype = winreg.EnumValue(key, idx)
                                if vtype in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
                                    expanded = os.path.expandvars(str(vdata))
                                    p = Path(expanded)
                                    # Only accept if it looks like a save path
                                    if p.is_dir() and len(expanded) > 3:
                                        # Additional validation: check if path contains save-related terms
                                        path_lower = str(p).lower()
                                        if any(indicator in path_lower for indicator in _hints):
                                            found.append(str(p))
                                idx += 1
                            except OSError:
                                break
                
                # Only recurse into subkeys that might be game-related
                sub_idx = 0
                while True:
                    try:
                        child = winreg.EnumKey(key, sub_idx)
                        child_lower = child.lower()
                        
                        # Skip obvious non-game keys
                        skip_keys = {'microsoft', 'windows', 'system', 'software', 'classes', 
                                   'policies', 'secure', 'trusted', 'network', 'internet'}
                        if child_lower not in skip_keys:
                            _scan_key(hkey, f"{sub_key}\\{child}", depth + 1)
                        sub_idx += 1
                    except OSError:
                        break
        except (OSError, PermissionError):
            pass

    # Scan both HKCU\Software and HKLM\Software for broader coverage
    _scan_key(winreg.HKEY_CURRENT_USER, "Software")
    if not hkcu_only:
        _scan_key(winreg.HKEY_LOCAL_MACHINE, "Software")

    return found


# ── Scoring ───────────────────────────────────────────────────────────────────

def _score_folder(folder: Path, game_name: str, hints: list[str], exe_path: Optional[str] = None) -> int:
    """
    Enhanced scoring system that prioritizes exact game name/developer matches
    and root application paths over generic save folder hints.
    """
    score = 0
    name = folder.name.lower()
    path_str = str(folder).lower().replace("\\", "/")

    # Never score SaveSync's own data directory
    if is_own_data_path(folder):
        return 0
    # ...nor Ren'Py's own mirror of a save folder
    if is_renpy_sync_mirror(folder):
        return 0
    game_slug = match_slug(game_name)

    # Skip obvious non-save directories
    if name in _SKIP_DIRS:
        return 0
    for skip in _SKIP_DIRS:
        if f"/{skip}/" in path_str:
            return 0

    path_parts_slugged = [match_slug(part) for part in path_str.split("/")]
    path_slug = match_slug(path_str)

    # Build context slugs: game name + exe stem + parent folder
    context_slugs = []
    if game_slug and slug_weight(game_slug) >= 2:
        context_slugs.append(game_slug)
    if exe_path:
        exe_stem = Path(exe_path).stem.lower()
        if exe_stem not in _GENERIC_EXE_STEMS:
            exe_slug = match_slug(exe_stem)
            if exe_slug and slug_weight(exe_slug) > 3:
                context_slugs.append(exe_slug)
            else:
                # Stem too short or 3 chars (e.g. "ps", "pro", "run") — would hit
                # unrelated words like "apocalypse".  Use parent folder instead.
                _short_parent = match_slug(Path(exe_path).parent.name.lower())
                if _short_parent and slug_weight(_short_parent) >= 3:
                    context_slugs.append(_short_parent)
        else:
            parent_slug = match_slug(Path(exe_path).parent.name.lower())
            if parent_slug:
                context_slugs.append(parent_slug)

    # HIGH PRIORITY: Exact game name or developer match in path
    for slug in context_slugs:
        if slug_weight(slug) < 3:  # ≥3 chars required: prevents "ps" matching inside "apocalypse"
            continue
        if path_parts_slugged and slug == path_parts_slugged[-1]:  # Exact folder name match
            score += 120
            break
        elif slug in path_slug:
            for i, part in enumerate(path_parts_slugged):
                if slug in part and len(part) >= len(slug):
                    if i == len(path_parts_slugged) - 1:  # Last folder
                        if len(part) <= len(slug) + 3:
                            score += 90
                        else:
                            score += 40
                    else:  # Parent folder
                        score += 60
                    break
            break
    
    # MEDIUM PRIORITY: Known developer/publisher patterns
    # Only contribute if game name context is also present — otherwise
    # "steam"/"microsoft" in a path inflates scores for unrelated games.
    known_developers = {
        'valve', 'steam', 'epic', 'ubisoft', 'ea', 'electronic arts',
        'bethesda', 'rockstar', 'blizzard', 'activision', 'square enix',
        'capcom', 'konami', 'sega', 'nintendo', 'sony', 'microsoft'
    }
    
    has_any_context = any(slug in path_slug for slug in context_slugs if slug_weight(slug) >= 3)
    if has_any_context:
        for dev in known_developers:
            if dev in path_str:
                score += 25
                break
    
    # MEDIUM PRIORITY: Engine-specific validated paths only
    engine_validated_paths = [
        'locallow',  # Unity specific
        'saved',     # Unreal Engine specific  
        'renpy',     # Ren'Py specific
        'rpgmaker',  # RPG Maker specific
        'godot',     # Godot specific
    ]
    
    for engine_path in engine_validated_paths:
        if engine_path in path_str:
            # Only give engine points if there's also some game name context
            if any(slug in path_str for slug in context_slugs if slug_weight(slug) >= 3):
                score += 40
            else:
                score += 15  # Lower without game context
            break
    
    # LOW PRIORITY: Save folder hints (only if no higher priority matches
    # AND there's game-relevant context in the path).
    # Without game context, a save folder from a completely different game
    # must not receive hint-based points and should be penalised.
    has_context = any(slug in path_slug for slug in context_slugs if slug_weight(slug) >= 3)
    if has_context:  # Only consider hints with game context
        for hint in hints:
            if hint == name or hint in name.split("_") or name.startswith(hint):
                score += 20
                break
            if hint in name:
                score += 10
                break

    # PENALTY: Folders whose name looks like a save folder but have NO
    # game-name context in the entire path — they belong to another game.
    if not has_context:
        folder_save_hint = any(name.startswith(h) or h in name for h in hints)
        if folder_save_hint:
            score = max(0, score - 30)
    
    # PENALTY: Generic locations without strong game context
    if 'locallow' in path_str or 'appdata/local' in path_str:
        if score < 70:  # Only penalize if we don't have strong evidence
            score -= 20  # Significant penalty for generic locations
        elif score < 85:
            score -= 10  # Smaller penalty for moderate evidence
    
    # CONTENT ANALYSIS: Only consider content if we have some path relevance
    if score >= 20:  # Only check content for folders that already have some relevance
        try:
            entries = list(folder.iterdir())
            if not entries:
                return max(0, score - 10)  # Small penalty for empty folders
            
            files = [e for e in entries if e.is_file()]
            
            # Files with save extensions - strong signal
            save_files = [f for f in files if f.suffix.lower() in _SAVE_EXTENSIONS]
            if save_files:
                score += min(25, len(save_files) * 5)  # Reduced weight
            else:
                # No save files: if every file present has a skip-extension
                # (or a skip filename stem, e.g. "log"/"logs" regardless of
                # extension), this is an asset-only folder with no backup
                # content.
                _skip_all = SKIP_EXTENSIONS | DETECTION_SKIP_EXTENSIONS
                all_skippable = all(
                    f.suffix.lower() in _skip_all or not f.suffix
                    or f.stem.lower() in SKIP_FILENAME_STEMS
                    for f in files
                ) if files else True
                if all_skippable:
                    return max(0, score - 10)

            # Penalize directories with too many non-save files
            non_save_files = [f for f in files if f.suffix.lower() not in _SAVE_EXTENSIONS and 
                            f.suffix.lower() not in SKIP_EXTENSIONS and
                            f.stem.lower() not in SKIP_FILENAME_STEMS]
            if len(non_save_files) > 50:
                score -= 30  # Heavy penalty for directories with many non-save files
            elif len(non_save_files) > 20:
                score -= 15
                
            # Focus bonus: small, focused directories are more likely saves
            if len(entries) < 15:
                score += 5
            elif len(entries) > 100:
                score -= 15
                
        except (PermissionError, OSError):
            return 0
    
    # STRICTER THRESHOLDS
    # Require stronger evidence for positive identification
    return max(0, min(score, 120))


# ── Public API ────────────────────────────────────────────────────────────────

def _is_valid_save_context(path: Path, game_name: str, exe_path: Optional[str] = None, engine_detected: bool = False) -> bool:
    """
    Final validation filter that checks if a path has legitimate save context.
    This prevents false positives from generic directories.

    If engine_detected is True the path was found by an engine-specific detector
    and the save-indicator string check is skipped.
    """
    # Engine-specific detectors have high confidence; skip the string check
    if engine_detected:
        return True

    path_str = str(path).lower()
    game_slug = match_slug(game_name)

    generic_names = {'game', 'app', 'application', 'program', 'main'}
    is_generic_name = game_name.lower() in generic_names

    has_game_context = False
    if game_slug and game_slug in match_slug(path_str):
        has_game_context = True

    # Standard user-data roots where game folders often live without a "saves" subdirectory
    standard_roots = ['appdata', 'documents', 'my documents', 'userprofile']
    in_standard_root = any(r in path_str for r in standard_roots)

    # Strong game-name context in the path always validates — the folder
    # may be the game root itself (e.g. "SuperGameStoryRPG") which
    # doesn't contain "save" in the name but IS the game's install dir.
    if has_game_context and not is_generic_name:
        return True

    # Deliberately the SAME word list regardless of is_generic_name — this
    # is only a coarse first gate (line below: reject outright if NONE of
    # these appear anywhere in the path). The actual "require much
    # stronger evidence for a generic name" promise is kept by a separate,
    # genuinely strict check further down (folder name must be an EXACT
    # strong_save_folders match, not just contain one of these words, plus
    # a depth/location restriction) — that check returns definitively
    # either way, so this gate's word list never gets to be the deciding
    # factor for a generic name. An if/else assigning the identical list
    # here used to imply a distinction that didn't exist; collapsed.
    #
    # Sourced from the same user-extensible list Settings' "Save folder
    # hints" edits (see effective_save_hints) instead of a separate
    # hardcoded copy — this was the third verbatim copy of the same 5-word
    # list in this file, and the only one that ignored a user's own
    # customization entirely.
    #
    # "user" (bare, not just "userdata"/"user_data") is added back on top
    # of that shared list, not folded into it: the original hardcoded copy
    # here had it, effective_save_hints()'s SAVE_FOLDER_HINTS never did
    # (checked — it predates this consolidation and was already curated
    # without it), and the two lists differing on that one word was
    # deliberate divergence, not an oversight this cleanup gets to erase.
    # "user" alone matches practically any Windows profile path
    # ("C:\Users\<name>\..."), which is exactly why it does NOT belong in
    # the shared list that also drives general-scan folder SCORING
    # elsewhere (it would score nearly everything as save-like there) —
    # but as one more word in this specific coarse reject-gate, where a
    # match still has to clear a much stricter check afterward before
    # anything is actually accepted, it only restores this function's own
    # prior behavior.
    has_save_indicator = any(indicator in path_str
                             for indicator in (*effective_save_hints(), 'user'))

    # A folder in AppData/Documents that exactly matches the game slug is always
    # a valid candidate — games like "sol" store saves directly in
    # AppData/Roaming/sol/ without any "saves" subdirectory in the path.
    if has_game_context and in_standard_root and not is_generic_name:
        return True

    if not has_save_indicator:
        return False
    
    # For generic names, require much stronger evidence
    if is_generic_name:
        # Must be in a very specific save directory structure
        folder_name = path.name.lower()

        if folder_name not in _STRONG_SAVE_FOLDER_NAMES:
            return False
        
        # And must be reasonably close to exe or in standard location
        if exe_path:
            exe_dir = Path(exe_path).parent
            try:
                # Check if it's reasonably close to exe
                if _is_relative_to(path, exe_dir):
                    relative_parts = len(path.relative_to(exe_dir).parts)
                    return relative_parts <= 2  # Max 2 levels deep from exe for generic names
            except (ValueError, AttributeError, OSError):
                pass
        
        # Check if it's in standard save locations
        standard_save_roots = ['appdata', 'documents']
        if any(root in path_str for root in standard_save_roots):
            return True
        
        return False
    
    # If no game context, be much stricter
    # Only allow if it's a very clear save directory structure
    folder_name = path.name.lower()

    if folder_name in _STRONG_SAVE_FOLDER_NAMES:
        # Additional check: must be in a reasonable location
        if exe_path:
            exe_dir = Path(exe_path).parent
            try:
                # Check if it's reasonably close to exe
                if _is_relative_to(path, exe_dir):
                    relative_parts = len(path.relative_to(exe_dir).parts)
                    return relative_parts <= 3  # Max 3 levels deep from exe
            except (ValueError, AttributeError, OSError):
                pass
        
        # Check if it's in standard save locations
        standard_save_roots = ['appdata', 'documents', 'program files']
        if any(root in path_str for root in standard_save_roots):
            return True
    
    return False


@dataclass
class PathValidation:
    """Result of validating a save path."""
    ok: bool
    warning: str = ""


def validate_save_path(path_str: str) -> PathValidation:
    """Check if a path looks like a valid save location.
    Returns ok=True if usable, ok=False with a warning message otherwise."""
    from core.registry_saves import is_registry_path, registry_key_exists
    if is_registry_path(path_str):
        # Virtual registry entry: valid when the key exists (and inside the
        # allowed HKCU\Software area — registry_key_exists enforces that).
        if registry_key_exists(path_str):
            return PathValidation(ok=True)
        return PathValidation(ok=False, warning=i18n.t('errors.path_not_found'))
    p = Path(path_str)

    if not p.exists():
        return PathValidation(ok=False, warning=i18n.t('errors.path_not_found'))

    if p.is_file():
        # Individual file — always ok (e.g. single .sav beside exe)
        return PathValidation(ok=True)

    if not p.is_dir():
        return PathValidation(ok=False, warning=i18n.t('errors.path_not_file_or_directory'))

    try:
        entries = list(p.iterdir())
    except (PermissionError, OSError):
        return PathValidation(ok=False, warning=i18n.t('errors.cannot_read_directory'))

    if not entries:
        return PathValidation(ok=False, warning=i18n.t('errors.folder_empty_no_saves'))

    files = [e for e in entries if e.is_file()]
    if not files:
        return PathValidation(ok=False, warning=i18n.t('errors.folder_contains_no_files'))

    # Check if any file has a save-like extension
    _NON_SAVE_ONLY = {".exe", ".dll", ".so", ".dylib", ".bin", ".o", ".lib", ".pdb", ".sys"}
    exts = {f.suffix.lower() for f in files}
    if exts and exts.issubset(_NON_SAVE_ONLY):
        return PathValidation(ok=False, warning=i18n.t('errors.folder_only_executables'))

    return PathValidation(ok=True)


def detect_save_paths(
    game_name: str,
    exe_path: Optional[str] = None,
    pid: Optional[int] = None,
    appid: Optional[str] = None,
    live_only: bool = False,
    correlate_paths: Optional[list[str]] = None,
) -> list[str]:
    """
    Detect save data locations for a game. Results sorted by confidence.
    
    Args:
        game_name: Display name of the game
        exe_path:  Path to the game executable (used for relative searches)
        pid:       Running PID (enables live open-file detection, most accurate)
        live_only: Only use live open-file tracking; skip engine/registry/fs scans
    """
    _begin_detection_run()   # cancels from earlier runs must not leak in
    if not game_name:
        game_name = ""
    config = get_config()
    hints  = effective_save_hints()
    # Entry trace. Called every live-tracking poll for a running game (as
    # often as every 60s) as well as the rarer full/manual scans — routine
    # either way, and the caller already logs at INFO when a poll actually
    # turns up something new (see ui.main_window's "Live tracking found new
    # path" line).
    logger.debug("detect_save_paths: cancel=%s hints=%d terms_start=%s",
                _is_cancelled(), len(hints), game_name[:50])
    seen: set[str] = set()
    results: list[str] = []

    # What this game was built with, read once. It decides which extensions
    # count as saves at all, and the last step of this function throws away
    # any folder it thinks holds nothing — so a game whose saves are all
    # ".dat" (Artemis, Unity, Godot, GameMaker) needs it or it ends with no
    # save path at all.
    from core.engines.game_engine import detect_engine as _detect_engine
    game_engine = _detect_engine(exe_path=exe_path) if exe_path else ""

    # Build ranked search terms: display name, exe stem (CamelCase-split),
    # install folder stem, and appid number.
    search_terms: list[str] = [game_name] if game_name else []

    if exe_path:
        import re as _re
        exe_stem = Path(exe_path).stem
        _exe_clean = match_slug(exe_stem)
        if exe_stem.lower() not in _GENERIC_EXE_STEMS and slug_weight(_exe_clean) > 3:
            # CamelCase → spaced (e.g. "SuperGameStoryRV" → "Super Game Story RV")
            spaced = _re.sub(CAMEL_SPLIT_RE, ' ', exe_stem).strip()
            for t_ in [exe_stem, spaced]:
                if t_ and t_ not in search_terms:
                    search_terms.append(t_)
        elif exe_stem.lower() not in _GENERIC_EXE_STEMS:
            # Stem too short (e.g. "ps.exe") — use parent folder name for matching
            parent_name = Path(exe_path).parent.name
            if parent_name and parent_name.lower() not in _GENERIC_EXE_STEMS:
                spaced_p = _re.sub(CAMEL_SPLIT_RE, ' ', parent_name).strip()
                for t_ in [parent_name, spaced_p]:
                    if t_ and t_ not in search_terms:
                        search_terms.append(t_)
        else:
            # Generic exe — try to get name from parent folder instead
            parent_name = Path(exe_path).parent.name
            if parent_name and parent_name.lower() not in _GENERIC_EXE_STEMS:
                spaced_p = _re.sub(CAMEL_SPLIT_RE, ' ', parent_name).strip()
                for t_ in [parent_name, spaced_p]:
                    if t_ and t_ not in search_terms:
                        search_terms.append(t_)

    if appid:
        import re as _re2
        game_id = _re2.sub(r'^.*?://', '', appid)
        game_id = _re2.sub(r'^.*/', '', game_id)
        if game_id and game_id not in search_terms:
            search_terms.append(game_id)

    # Get user's deselected paths for this game (if available)
    deselected_paths = set()
    from core.library import get_library
    library = get_library()
    try:
        game_entry = library.get_by_exe(exe_path) if exe_path else None
    except Exception:
        game_entry = None
    # Paths the user trashed for this game (Settings lists them as excluded): not proposed again,
    # whichever route finds them. Exactly those folders - see is_rejected_save_path - and not
    # one the game lists as a save path today.
    rejected_keys: set[str] = set()
    if game_entry is not None:
        deselected_paths = set(config.get("auto_scan_deselected_paths", {}).get(game_entry.id, []))
        try:
            raw_deleted = (config.get("auto_scan_deleted_paths", {}) or {}).get(game_entry.id) or []
            confirmed_keys = {_rule_key(p) for p in (game_entry.save_paths or []) if p}
            rejected_keys = {_rule_key(p) for p in raw_deleted if p} - confirmed_keys
        except Exception:
            rejected_keys = set()

    def _add(path_str: str, is_live_result: bool = False, engine_detected: bool = False):
        # Virtual registry entries (registry:HKCU\...) short-circuit every
        # filesystem check below — the linkage/precision work was already
        # done by the strict key matching in core.registry_saves. Only the
        # user-deselection filter and dedupe apply.
        from core.registry_saves import is_registry_path as _is_reg
        if _is_reg(path_str):
            if path_str in deselected_paths:
                return
            key = path_str.lower()
            if key not in seen:
                seen.add(key)
                results.append(path_str)
                logger.debug(f"Added registry save entry: {path_str}")
            return

        # Never detect SaveSync's own data directory, or any other folder that is never a save location, as a game save path
        if is_never_save_location(path_str):
            logger.debug(f"Skipping a folder that is never a save location: {path_str}")
            return

        # Skip paths whose components match _SKIP_DIRS (lib, savesync, etc.),
        # unless the engine this game was built with is one that genuinely
        # saves under such a folder — see _engine_allows_skipped_path.
        if is_skipped_save_location(path_str, exe_path or ""):
            logger.debug(f"Skipping path with skip dir: {path_str}")
            return

        # Skip paths that user has previously deselected
        if path_str in deselected_paths:
            logger.debug(f"Skipping deselected path: {path_str}")
            return

        # ...or deleted (Settings: excluded paths)
        if rejected_keys and _rule_key(path_str) in rejected_keys:
            logger.debug(f"Skipping excluded path: {path_str}")
            return

        key = str(Path(path_str)).lower()
        if key not in seen:
            # Live tracking results get priority — skip final validation
            if is_live_result:
                seen.add(key)
                results.append(path_str)
                logger.debug(f"Added live tracking result: {path_str}")
            else:
                # Validate against all search terms so short exe-stem names
                # like "sol" are found even when game_name is different.
                valid = engine_detected or any(
                    _is_valid_save_context(Path(path_str), term, exe_path, engine_detected)
                    for term in search_terms if term
                )
                if valid:
                    seen.add(key)
                    results.append(path_str)

    # Strategy 1: Live open-file tracking (highest confidence, only when running)
    if pid:
        _t_live0 = time.time()   # [DIAG]
        live_paths = _live_save_paths(pid)
        _live_ms = (time.time() - _t_live0) * 1000   # [DIAG]
        for p in live_paths:
            _add(p, is_live_result=True)
        logger.debug(f"Live tracking strategy found {len(live_paths)} paths "
                    f"[DIAG live_ms={_live_ms:.0f}]")

    # When live_only is set, skip the registry/generic-fs strategies (3-4 —
    # the broad, low-precision sources), but still check known engine-
    # specific locations (Strategy 2) for RECENT activity. This matters for
    # engines that do fast atomic (open→write→close) saves — e.g. Ren'Py
    # writing an autosave on every scene change — where the save file is
    # only open for a fraction of a second and a periodic open-file-handle
    # poll (Strategy 1 above) can easily miss the brief window entirely,
    # even though the file on disk is genuinely brand new. Gating by mtime
    # keeps this precise: a KNOWN location is only trusted if something in
    # it was actually touched since the game launched, so an old/unrelated
    # engine folder still can't sneak in just because it's a recognised path.
    if live_only:
        if exe_path:
            try:
                # Feed the same exe-stem / install-folder slugs the non-live
                # Strategy 2 uses (below), so a roaming engine folder — e.g.
                # Ren'Py's AppData/RenPy/<save_directory> — is matched by the
                # install identity even when its name diverges from the library
                # display name (the case where the roaming save used to be
                # invisible in live tracking).
                _ep = Path(exe_path)
                _live_extra: list[str] = []
                for _t in (_ep.stem, _ep.parent.name):
                    _t = strip_version_tokens(_t or "")
                    if _t and _t.lower() not in _GENERIC_EXE_STEMS:
                        _live_extra.append(_t)
                _engine_hits_live = _engine_paths(exe_path, game_name, appid, extra_terms=_live_extra)
            except Exception:
                _engine_hits_live = []
            since_ts = None
            if pid:
                try:
                    import psutil as _psutil
                    since_ts = _psutil.Process(pid).create_time()
                except Exception:
                    since_ts = None
            if since_ts is None:
                since_ts = time.time() - 300   # conservative fallback: last 5 min
            for score, p in _engine_hits_live:
                if score >= 50 and _dir_has_recent_activity(p, since_ts):
                    _add(p, is_live_result=True)
                    logger.debug(f"Live-only: engine path passed recency check → {p}")

            # Registry-pointed folders (mixed games: progress in files at a
            # folder the game records under its own HKCU key). Same recency
            # gate as engine hits; HKCU only — a full HKLM sweep every
            # 60 s poll would be far too heavy.
            _reg_terms = ([game_name] if game_name else []) + _live_extra
            try:
                _reg_paths: list[str] = []
                for _rt in _reg_terms:
                    for _rp in _registry_save_paths(_rt, hkcu_only=True):
                        if _rp not in _reg_paths:
                            _reg_paths.append(_rp)
                for p in _reg_paths:
                    if _dir_has_recent_activity(p, since_ts):
                        _add(p, is_live_result=True)
                        logger.debug(f"Live-only: registry folder passed recency check → {p}")
            except Exception as e:
                logger.debug(f"Live-only registry check failed: {e}")

            # Temporal correlation: an engine-container folder whose name
            # shares nothing with the game (Ren'Py save_directory set to
            # the internal title) is claimed when its write time matches an
            # already-associated path's write time — the simultaneous
            # double-write IS the association.
            if correlate_paths:
                _t_corr0 = time.time()   # [DIAG]
                try:
                    _own_id = game_entry.id if game_entry is not None else ""
                    _corr_results = list(correlated_engine_paths(
                        exe_path, correlate_paths, since_ts, own_game_id=_own_id))
                    for p in _corr_results:
                        _add(p, is_live_result=True)
                    _corr_ms = (time.time() - _t_corr0) * 1000   # [DIAG]
                    # Every poll, and a same-instant no-op whenever
                    # save_correlation_enabled is off (its own default) —
                    # not worth an INFO line each time.
                    logger.debug(f"[DIAG] correlated_engine_paths: "
                                f"known_paths={len(correlate_paths)} "
                                f"found={len(_corr_results)} "
                                f"total={_corr_ms:.0f}ms")   # [DIAG]
                except Exception as e:
                    logger.debug(f"Live-only correlation check failed: {e}")

            # Saves INSIDE registry values (Unity PlayerPrefs): gate on the
            # key tree's real last-write timestamp — the registry
            # equivalent of the folder mtime check above.
            try:
                from core.registry_saves import (find_registry_value_keys,
                                                 registry_last_write)
                for rp in find_registry_value_keys(_reg_terms):
                    if registry_last_write(rp) >= since_ts - 2.0:
                        _add(rp, is_live_result=True)
                        logger.debug(f"Live-only: registry key passed last-write check → {rp}")
            except Exception as e:
                logger.debug(f"Live-only registry value-key check failed: {e}")

        # Normalize live results too: expand_selectable_paths only merges a
        # subtree into a folder that has DIRECT files (which live-tracking
        # parents always do — they're the parents of written files), so the
        # precision of Strategy 1 is preserved; what this adds is exact-dup
        # removal and never returning both "game" and "game/save".
        results = expand_selectable_paths(results, engine=game_engine)
        logger.debug(
            f"Live-only tracking found {len(results)} save paths for '{game_name}'"
        )
        return results

    # Strategy 2: Engine-specific paths — ALL scores, deduplicated
    # Cache engine_hits to avoid calling _engine_paths twice
    engine_hits = []
    if exe_path:
        extra = [t for t in search_terms if t != game_name]
        engine_hits = sorted(_engine_paths(exe_path, game_name, appid, extra_terms=extra), key=lambda x: -x[0])
        logger.info(f"_engine_paths returned {len(engine_hits)} hits: {[(s, p) for s, p in engine_hits]}")
        for score, p in engine_hits:
            # Only the engine's OWN paths (Ren'Py container 92, RPG Maker
            # 90/82/92, Unity LocalLow 88/85, Godot 86, AliceSoft 90, Bakin
            # 92, Tyrano 92 — the declared per-engine exceptions, including
            # engines that save inside a "data" folder like Bakin) are
            # trusted enough to skip the save-indicator string check. The
            # generic ones (saves 72, save/SaveData 70, data 55, user 50,
            # keyword 68, appid 75) stay candidates but must pass
            # _is_valid_save_context, so a game's asset "data" folder is
            # not offered as a save location unless it has game context.
            # Direct save-file drops (drag & drop of a .sav into the cheat
            # editor) never go through this filter at all — they open via
            # open_save() regardless of the library.
            if score >= 82:
                _add(p, engine_detected=True)
            else:
                _add(p, engine_detected=False)

    # Strategy 3: Registry (Windows). The game linkage was already
    # established by the STRICT key-name match inside _registry_save_paths
    # (exact slug equality), so the folder must be trusted like an engine
    # hit — name-similarity validation would reject perfectly good targets
    # ("...\CompanyName\SavedGames" rarely contains the game name) and
    # silently threw the whole strategy away.
    for p in _registry_save_paths(game_name):
        _add(p, engine_detected=True)

    # Strategy 3b: saves living INSIDE registry values (Unity PlayerPrefs:
    # HKCU\Software\<Vendor>\<Product> full of REG_BINARY prefs). Proposed
    # as virtual "registry:HKCU\..." entries that the backup engine
    # exports/restores as JSON inside the zip.
    try:
        from core.registry_saves import find_registry_value_keys
        for rp in find_registry_value_keys(search_terms):
            _add(rp, engine_detected=True)
    except Exception as e:
        logger.debug(f"Registry value-key detection failed: {e}")

    # Strategy 4: Filesystem scan
    search_roots: list[Path] = list(_resolve_watch_paths(config))
    # With the appid known, this game's own Proton prefix goes to the FRONT:
    # it is where a Windows game running under Proton actually saves, and
    # searching it first is both cheaper and more likely to be right than
    # walking every prefix on the machine.
    if appid:
        for _pfx in reversed(compat_prefix_roots(str(appid))):
            if _pfx not in search_roots:
                search_roots.insert(0, _pfx)
    if exe_path:
        exe_dir = Path(exe_path).parent
        for p in [exe_dir, exe_dir.parent]:
            if p.exists():
                search_roots.insert(0, p)
        # Walk up the parent chain for Ren'Py and other engines where the
        # exe is buried inside lib/windows-i686/ or similar platform dirs.
        # Stop when we either cross the filesystem root or land on a dir
        # whose name doesn't look like an engine/platform directory.
        _RENPY_PLATFORM_DIRS = frozenset({
            'windows-i686', 'windows-x86_64', 'win64', 'win32',
            'linux-i686', 'linux-x86_64', 'linux-arm64',
            'darwin', 'macos', 'mac', 'universal',
            'lib', 'bin', 'binaries', 'common', 'engine',
        })
        _cur = exe_dir.parent
        while _cur != _cur.parent:  # stop at filesystem root
            if _cur.name.lower() in _RENPY_PLATFORM_DIRS:
                _up = _cur.parent
                if _up.exists() and _up not in search_roots:
                    search_roots.insert(0, _up)
                _cur = _up
            else:
                break

    candidates: list[tuple[int, Path]] = []
    logger.info("Search roots (%d): %s", len(search_roots),
        [str(r)[-50:] for r in search_roots])
    # Scan with every search term so the detector finds folders named after
    # the exe stem or CamelCase variant when the display name doesn't match.
    for root in search_roots:
        for term in search_terms:
            if not term:
                continue
            logger.info("SCAN root=%s term=%s depth=0 start candidates=%d",
                str(root)[-50:], term[:30], len(candidates))
            try:
                before = len(candidates)
                _scan_dir(root, term, hints, candidates, depth=0, max_depth=4, exe_path=exe_path)
                added = len(candidates) - before
                if added:
                    logger.info("SCAN root=%s term=%s depth=0 done +%d total=%d",
                        str(root)[-50:], term[:30], added, len(candidates))
            except OSError as e:
                logger.debug(f"Scan I/O error in {root} ({term!r}): {e}")
            except Exception as e:
                logger.warning(f"Scan error in {root} ({term!r}): {e}")

    # Lower engine paths (score 40-49) — reuse cached engine_hits
    if exe_path:
        for score, p in engine_hits:
            if 40 <= score < 50:
                key = str(Path(p)).lower()
                if key not in seen:
                    candidates.append((score, Path(p)))

    # Merge filesystem results — raise minimum quality threshold significantly
    # Only accept high-confidence matches to avoid false positives
    MIN_CONFIDENCE_THRESHOLD = 75  # Increased from 60 - much stricter
    MAX_RESULTS_PER_GAME = 3       # Reduced from 5 - fewer results
    
    if candidates:
        logger.info("Top candidates: %s",
            [(s, str(p)[-60:]) for s, p in sorted(candidates, key=lambda x: -x[0])[:5]])
    
    def _user_excluded(path_str: str) -> bool:
        """Answers the user already gave (deselected, or excluded in Settings) and the folders
        that are never a save location - what _add applies to every other route, and this one
        used to skip: it put its candidates straight into the results, so a folder the user
        had excluded came back from every scan."""
        return (path_str in deselected_paths
                or (bool(rejected_keys) and _rule_key(path_str) in rejected_keys)
                or is_never_save_location(path_str))

    for score, path in sorted(candidates, key=lambda x: -x[0]):
        if len(results) >= MAX_RESULTS_PER_GAME:
            break
        key = str(path).lower()
        if _user_excluded(str(path)):
            logger.debug(f"Skipping excluded scan candidate: {path}")
            continue
        if key not in seen and score >= MIN_CONFIDENCE_THRESHOLD:
            # Validate against every search term — a path found via a short
            # exe stem must pass context check with that term, not just the
            # display name (which may not match the folder at all).
            valid = any(
                _is_valid_save_context(path, term, exe_path)
                for term in search_terms if term
            )
            if valid:
                seen.add(key)
                results.append(str(path))
                logger.info("RESULT added: %s (score=%d)", path, score)
            else:
                logger.info("SKIPPED (validation failed): %s (score=%d)", path, score)

    # ── Normalization: independent selectable entries, no compaction ───────
    # Folders without direct files are expanded into per-subfolder entries;
    # a subtree is merged into one entry only when the main folder itself
    # holds selectable files; duplicates like "game" + "game/save" collapse
    # to just "game/save".
    results = expand_selectable_paths(results, engine=game_engine)

    logger.info(
        f"Detected {len(results)} save paths for '{game_name}' "
        f"(live:{bool(pid)}, engine:{bool(exe_path)}, fs:{len(candidates)})"
    )
    return results


def _selectable_skip_sets(include_detection_excluded: bool = True,
                          engine: str = "") -> tuple[set, set, set]:
    """(skip_extensions, skip_dirs, skip_filename_stems) shared by every
    "does this path contain anything worth showing/backing up?" check —
    single source of truth for auto-scan filtering, add-game general scan,
    and path expansion.

    *engine*, when known, narrows the detection-only exclusions: ".dat" is
    engine data in RPG Maker and a save in Unity, so the same blanket rule
    cannot be right for both. Unknown engine keeps the broad list, which is
    the safe direction — a save that is merely not auto-detected can still
    be added by hand, while noise proposed as a save cannot be un-seen.
    """
    from core.backup import _BACKUP_SKIP_EXTENSIONS, _BACKUP_SKIP_DIRS
    from core.engines.game_engine import detection_skip_extensions
    exts = set(_BACKUP_SKIP_EXTENSIONS)
    if include_detection_excluded:
        exts |= detection_skip_extensions(engine)
    return exts, set(_BACKUP_SKIP_DIRS), set(SKIP_FILENAME_STEMS)


def _is_selectable_file(f: Path, skip_exts: set, skip_stems: set) -> bool:
    """True if *f* would actually be backed up / shown as selectable —
    neither a skip-extension nor a skip-filename-stem (e.g. "log"/"logs",
    any extension) match."""
    return f.suffix.lower() not in skip_exts and f.stem.lower() not in skip_stems


def path_has_backup_content(path_str, include_detection_excluded: bool = True,
                            engine: str = "") -> bool:
    """True if *path_str* (file or directory, recursive) contains at least
    one file that would actually be backed up / shown as selectable.

    Unreadable paths return True (conservative: never hide what we can't
    inspect). Shared helper — do not duplicate this walk elsewhere."""
    from core.registry_saves import is_registry_path, registry_has_values
    if is_registry_path(str(path_str)):
        return registry_has_values(str(path_str))
    skip_exts, skip_dirs, skip_stems = _selectable_skip_sets(
        include_detection_excluded, engine)
    p = Path(path_str)
    try:
        if p.is_file():
            return _is_selectable_file(p, skip_exts, skip_stems)
        if not p.is_dir():
            return False
        for f in p.rglob("*"):
            if not f.is_file():
                continue
            if not _is_selectable_file(f, skip_exts, skip_stems):
                continue
            try:
                rel_parts = f.relative_to(p).parts
                if any(part.lower() in skip_dirs for part in rel_parts[:-1]):
                    continue
                if engine_data_between(p, rel_parts):
                    continue            # (Ren'Py's mirror of this folder, Unity's own files: not content)
            except ValueError:
                pass
            return True
    except (PermissionError, OSError):
        return True   # can't read → conservative: treat as having content
    return False


def _dir_has_direct_selectable_file(p: Path, engine: str = "") -> bool:
    """True if *p* directly (non-recursively) contains at least one file
    that would actually be shown/backed up (not a skip-extension or
    skip-filename-stem file)."""
    skip_exts, _, skip_stems = _selectable_skip_sets(engine=engine)
    try:
        for child in p.iterdir():
            if child.is_file() and _is_selectable_file(child, skip_exts, skip_stems):
                return True
    except (PermissionError, OSError):
        return True   # can't read → conservative: treat as having content
    return False


def expand_selectable_paths(paths: list[str], max_expand_depth: int = 3,
                            engine: str = "") -> list[str]:
    """Normalize detected save paths into independent, selectable entries.

    *engine*, when the caller knows it, decides which extensions count as
    files at all. It matters here more than anywhere: Artemis writes every
    one of its saves as a ``.dat``, and ``.dat`` is on the broad skip list
    because for most engines it is game data. Without the engine, a folder
    holding nothing but Artemis saves looks empty, is expanded instead of
    kept, has no subfolders to expand into, and the game ends up with no save
    path at all. The same is true of Unity, Godot and GameMaker.

    Rules (per explicit product requirement — no path "compaction"):
    - Each folder is its own entry; entries are never silently merged into
      a parent that happens to also be detected.
    - A folder is kept AS ONE entry (subtree merged) ONLY when it directly
      contains one or more selectable files — e.g. ``save/`` holding both
      files and a ``profile/`` subfolder stays a single ``save`` entry.
    - A folder with NO direct files but with subfolders is EXPANDED: each
      non-excluded subfolder becomes its own entry (recursively, up to
      *max_expand_depth*), so ``game/`` with only ``save/`` inside yields
      ``game/save`` — never both ``game`` and ``game/save``.
    - Exact duplicates (case/normalization differences) are removed, and a
      descendant is dropped when a kept ancestor entry already covers it.
    - Individual file entries pass through untouched.
    """
    from core.backup import _BACKUP_SKIP_DIRS
    from core.registry_saves import is_registry_path as _is_reg
    # Configured hints (not the hardcoded constant alone) drive the
    # install-root subfolder pick below, like the rest of detection.
    _hints = effective_save_hints()

    # Virtual registry entries pass through untouched (dedupe only): there
    # is no subtree to expand and no files to inspect.
    reg_entries: list[str] = []
    _reg_seen: set[str] = set()
    fs_paths: list[str] = []
    for p in paths:
        if _is_reg(p):
            if p.lower() not in _reg_seen:
                _reg_seen.add(p.lower())
                reg_entries.append(p)
        else:
            fs_paths.append(p)
    paths = fs_paths

    # Step 1: exact-duplicate removal (case-insensitive, resolved)
    resolved_map: dict[str, str] = {}
    for p in paths:
        try:
            key = str(Path(p).resolve()).lower()
        except Exception:
            key = str(p).lower()
        if key not in resolved_map:
            resolved_map[key] = p
        else:
            # Case/normalization collision: keep the variant that actually
            # exists on disk. Path.resolve() does NOT case-correct a path
            # component that doesn't exist, so a wrong-case (non-existent)
            # string can otherwise win the slot and make the real folder
            # vanish in _expand (which drops paths that are neither a file
            # nor a dir). Prefer an existing path over a stored missing one.
            try:
                if not Path(resolved_map[key]).exists() and Path(p).exists():
                    resolved_map[key] = p
            except OSError:
                pass

    _excluded_dirs = set(_SKIP_DIRS) | set(_BACKUP_SKIP_DIRS)

    def _expand(p: Path, depth: int, out: list[Path]):
        if _is_cancelled():
            return
        if p.is_file():
            out.append(p)
            return
        if not p.is_dir():
            return
        # Install/root folders (the game program lives right here) must NEVER
        # become a whole-folder entry: e.g. RPG Maker XP writes Save1.rxdata
        # beside Game.exe — the backup must cover those save files only, not
        # the entire installation. Emit the save-like files individually and
        # only follow save-named subfolders. Program detection is
        # platform-aware (see is_program_binary): a Linux game binary carries
        # no extension, so an ".exe" test never fired there.
        from core.resolvers import is_program_binary
        try:
            direct = list(p.iterdir())
        except (PermissionError, OSError):
            out.append(p)
            return
        if any(c.is_file() and is_program_binary(c) for c in direct):
            for f in sorted((c for c in direct
                             if c.is_file() and c.suffix.lower() in _SAVE_EXTENSIONS),
                            key=lambda c: c.name.lower()):
                out.append(f)
            for sub in sorted((c for c in direct if c.is_dir()
                               and c.name.lower() not in _excluded_dirs
                               and not is_renpy_sync_mirror(c)
                               and any(h in c.name.lower() for h in _hints)),
                              key=lambda c: c.name.lower()):
                _expand(sub, depth + 1, out)
            return
        if _dir_has_direct_selectable_file(p, engine):
            out.append(p)               # merged entry: files live right here
            return
        if depth >= max_expand_depth:
            # Depth cap reached with no direct files: keep as-is rather than
            # dropping a subtree that may still contain saves further down.
            try:
                if any(True for _ in p.iterdir()):
                    out.append(p)
            except (PermissionError, OSError):
                out.append(p)
            return
        subdirs = []
        try:
            subdirs = [c for c in p.iterdir()
                       if c.is_dir() and c.name.lower() not in _excluded_dirs
                       and not is_renpy_sync_mirror(c)]
        except (PermissionError, OSError):
            out.append(p)               # unreadable: keep original entry
            return
        if not subdirs:
            return                      # empty / excluded-only folder → drop
        for sub in sorted(subdirs, key=lambda c: c.name.lower()):
            _expand(sub, depth + 1, out)

    expanded: list[Path] = []
    for original in resolved_map.values():
        _expand(Path(original), 0, expanded)

    # Step 2: dedup expanded results and drop descendants already covered by
    # a kept ancestor (ancestors survive expansion only when merged — i.e.
    # they have direct files — so they genuinely cover their subtree).
    unique: list[Path] = []
    seen_keys: set[str] = set()
    for p in expanded:
        try:
            key = str(p.resolve()).lower()
        except Exception:
            key = str(p).lower()
        if key in seen_keys:
            continue
        seen_keys.add(key)
        unique.append(p)

    dir_entries = [p for p in unique if p.is_dir()]
    result: list[str] = []
    for p in unique:
        covered = False
        for anc in dir_entries:
            if anc == p:
                continue
            try:
                p.relative_to(anc)
            except ValueError:
                continue
            covered = True
            logger.debug(f"Dedup: dropping {p} (covered by merged entry {anc})")
            break
        if not covered:
            result.append(str(p))
    return result + reg_entries


def _scan_dir(
    root: Path,
    game_name: str,
    hints: list[str],
    results: list,
    depth: int,
    max_depth: int,
    max_results: int = 300,
    exe_path: Optional[str] = None,
):
    if depth > max_depth or len(results) >= max_results or _is_cancelled():
        if len(results) >= max_results and depth <= 1:
            logger.info("SCAN exit depth=%d buffer full (%d)", depth, len(results))
        return
    if depth <= 1:
        logger.info("SCAN enter root=%s depth=%d buf=%d", root.name, depth, len(results))
    try:
        for entry in root.iterdir():
            if _is_cancelled():
                return
            if not entry.is_dir():
                continue
            if entry.name.lower() in _SKIP_DIRS:
                continue
            # Ren'Py's own mirror of a save folder: by place, never by name
            if entry.name.lower() == "sync" and is_renpy_sync_mirror(entry):
                continue
            # Chromium/CEF/Electron's OWN internal bookkeeping ("Stability",
            # "Crashpad", …) inside a "User Data" browser-profile tree many
            # games embed for an overlay, launcher or in-game UI — never a
            # game's own data, unlike a PROFILE folder ("Default" and the
            # rest), which routinely holds a game's real save data as its
            # own subfolder and must stay recursable. See
            # is_chromium_internal_dir's own docstring.
            if is_chromium_internal_dir(entry):
                continue
            # Skip Unity engine asset directories: "<GameName>_Data/" contains
            # engine resources (shaders, assets, managed dlls) — never saves.
            if entry.name.endswith("_Data") or entry.name.endswith("_data"):
                continue
            # Skip Ren'Py engine dir only when it's next to the exe (game
            # install directory), NOT when it's in AppData/Roaming/RenPy/
            # where roaming saves live.
            if entry.name.lower() == 'renpy':
                parent_str = str(entry.parent).lower()
                if 'appdata' not in parent_str and 'roaming' not in parent_str:
                    continue
            if len(results) >= max_results:
                logger.info("SCAN exit depth=%d at entry=%s buffer full (%d)", depth, entry.name, len(results))
                return
            score = _score_folder(entry, game_name, hints, exe_path=exe_path)
            # Add every game-relevant folder as a candidate; the final
            # validation (MIN_CONFIDENCE_THRESHOLD=75) will filter them.
            # We keep the candidate list broad because save folders can
            # have arbitrary names that no hint list can fully cover.
            if score > 0:
                results.append((score, entry))
                if entry.name.lower() == 'saves' or score >= 100:
                    logger.info("SCAN entry score=%d depth=%d name=%s parent=%s", score, depth, entry.name, entry.parent.name)
                if score >= 75:
                    logger.info("CANDIDATE (score=%d): %s", score, entry)
            # Recurse into game-relevant folders that might contain saves.
            # At depth >= 1 we only recurse if the folder name contains a
            # save hint — otherwise the parent-path context bonus (+60)
            # triggers wasteful deep recursion into every subdirectory of
            # the game folder (Characters/, gui/, images/, …), filling
            # the candidate buffer before we ever reach saves/ at depth 1.
            # We do NOT use score < 80 as a recursion gate: game root
            # folders score high (exact slug match) but must still be
            # recursed into to reach nested save dirs.
            hint_match = any(h in entry.name.lower() for h in hints)
            # A Chromium profile subdirectory (Default, Profile 1, Guest
            # Profile) directly under "User Data" never matches a save
            # hint by name, yet a game embedding Chromium/CEF/NW.js
            # routinely writes its own real save data one level inside
            # exactly this folder — confirmed on a real Electron game:
            # "User Data/Default/<GameName>/*.rpgsave" sat right there,
            # and without this the scan hint-gated it out before ever
            # looking, never reaching a real save folder at all.
            is_chromium_profile_subdir = (
                entry.parent.name.lower() == _CHROMIUM_PROFILE_DIR
                and (entry.name.lower() in _CHROMIUM_PROFILE_SUBDIRS
                     or _CHROMIUM_PROFILE_RE.match(entry.name.lower())))
            if depth < max_depth:
                if depth >= 1 and not hint_match and not is_chromium_profile_subdir:
                    pass  # non-save directory, skip recursion
                else:
                    _scan_dir(entry, game_name, hints, results, depth + 1, max_depth, max_results, exe_path=exe_path)
    except (PermissionError, OSError):
        pass

def general_scan_paths(game_name: str, exe_path: str, hints: list[str],
                       already: list[str],
                       extra_terms: "list[str] | None" = None,
                       should_stop=None,
                       timeout_s: float = 0,
                       require_backup_content: bool = False) -> list[str]:
    """The "general/extended scan" shared by the add-game dialog's
    DetectWorker and the at-exit auto-scan worker: walk the standard save
    roots (exe folder first) with _scan_dir for every search term, re-score
    each candidate against the real game name, and return the paths worth
    adding (score >= 60, not already in *already*, deduped).

    *extra_terms* adds search terms beyond the display name (exe stem,
    CamelCase split). *should_stop* is polled between units of work;
    *timeout_s* > 0 bounds the whole walk. *require_backup_content* also
    drops folders whose content is entirely excluded (dll/exe/engine data).
    The caller merges the result and runs expand_selectable_paths on the
    combined set.
    """
    import time as _time
    from core.engines.game_engine import detect_engine
    start = _time.time()
    # Read once per scan: the engine decides whether ".dat" is a save here.
    _engine = detect_engine(exe_path=exe_path) if exe_path else ""

    def _stopped() -> bool:
        if should_stop is not None and should_stop():
            return True
        return timeout_s > 0 and (_time.time() - start) > timeout_s

    terms = [game_name] + [t for t in (extra_terms or [])
                           if t and t != game_name]
    search_roots = _resolve_watch_paths()
    if exe_path:
        exe_dir = Path(exe_path).parent
        if exe_dir.exists():
            search_roots.insert(0, exe_dir)   # prioritize the game directory

    candidates: list = []
    for root in search_roots:
        if _stopped():
            break
        for term in terms:
            if _stopped():
                break
            try:
                _scan_dir(root, term, hints, candidates,
                          depth=0, max_depth=4, exe_path=exe_path)
            except Exception as e:
                logger.debug(f"General scan error in {root} ({term!r}): {e}")

    already_set = {str(p) for p in already}
    # A Ren'Py install's own folders - the install root and its "game" folder - score well
    # (their parent is named after the game) but are the game, not its saves: they hold the
    # scripts, images and fonts, and proposing "game" also swallowed "game/saves" in the merge
    # that follows (a folder with files of its own covers what is inside it). The saves are a
    # known place of their own (see _renpy_install_save_dirs).
    not_saves: set = set()
    if exe_path:
        _rp_root = _renpy_install_root(Path(exe_path).parent)
        if _rp_root is not None:
            not_saves = {os.path.normcase(str(_rp_root)), os.path.normcase(str(_rp_root / "game"))}
    finals: list = []
    for score, path in candidates:
        if str(path) in already_set:
            continue
        if not_saves and os.path.normcase(str(path)) in not_saves:
            continue
        rescore = _score_folder(path, game_name, hints, exe_path=exe_path)
        combined = max(score, rescore) if rescore > 0 else score
        if combined > 0:
            finals.append((combined, path))

    MIN_GENERAL_THRESHOLD = 60   # slightly lower than live detection
    out: list[str] = []
    for score, path in sorted(finals, key=lambda x: -x[0]):
        p = str(path)
        if p in already_set or p in out or score < MIN_GENERAL_THRESHOLD:
            continue
        if require_backup_content and not path_has_backup_content(path, engine=_engine):
            logger.debug(f"General scan skip (no backup content): {path}")
            continue
        out.append(p)
    if candidates:
        logger.info(
            f"General scan for {game_name!r}: {len(candidates)} candidates "
            f"-> {len(out)} kept")
    return out
