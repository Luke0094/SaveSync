"""
SaveSync - Backup Manager
Creates, lists, and restores local versioned backups of save data.
"""
import copy
import json
import logging
import os
import platform
import shutil
import threading
import zipfile
from dataclasses import dataclass, asdict, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

_index_lock = threading.RLock()

from PySide6.QtCore import QObject, Signal

from core.constants import BACKUP_DIR, USER_DATA_DIR, MAX_LOCAL_BACKUPS, BACKUP_RETENTION_DAYS, MIN_KEPT_BACKUPS, SKIP_EXTENSIONS, SKIP_FILENAME_STEMS, get_install_folder_name
from core.constants import RESTORE_QUIET_SECONDS as _RESTORE_QUIET_SECONDS
from core.config_manager import get_config
from core.machine import get_machine_id
from core.zip_guard import NEVER_RESTORED_EXTENSIONS, is_never_restored
import i18n

# Extensions that should NEVER be in a save backup (game assets, binaries)
# Built on top of SKIP_EXTENSIONS (constants.py) with additional game-specific
# formats that the scanner intentionally keeps (they could be saves in some
# engines) but backup must never include.
_BACKUP_SKIP_EXTENSIONS = frozenset(SKIP_EXTENSIONS) | frozenset({
    ".dylib", ".bundle",        # macOS libraries
    ".pck", ".asset",           # game asset packages (not in SKIP_EXTENSIONS)
    ".bank", ".fsb",            # audio banks (FMOD, Wwise)
    ".dds", ".ktx", ".pvr",    # compressed textures (.dds not in SKIP)
    ".webm", ".bik", ".usm",   # game video formats (.webm not in SKIP)
    ".zip", ".rar", ".7z", ".tar", ".gz",  # archives
    ".tmp", ".temp", ".cache",  # temporary files
}) | NEVER_RESTORED_EXTENSIONS  # programs, scripts, shortcuts: no restore writes them either

# Filenames (stem, case-insensitive, extension irrelevant) that should NEVER
# be in a save backup — e.g. "log", "log.txt", "log.dat" are engine noise,
# not player data, no matter what extension they happen to have.
_BACKUP_SKIP_FILENAME_STEMS = SKIP_FILENAME_STEMS


_BACKUP_ID_RE = None


def is_safe_backup_id(backup_id) -> bool:
    """A backup id that can be used as a file name: letters, digits, "_", "-" and ".", no ".." - nothing that is a
    folder separator, a drive or a way out.

    Ids come from other machines too (a provider's index, a friend's offer), and every one becomes a path:
    ``{backup_id}.zip`` in the archive, on the provider, and ``restored_{backup_id}`` for a restore with nowhere
    else to go. An id with "../" in it wrote, deleted or restored outside the archive. Every id SaveSync makes
    itself (``<game id>_<date>_<time>[_n]``) matches."""
    global _BACKUP_ID_RE
    if _BACKUP_ID_RE is None:
        import re as _re
        _BACKUP_ID_RE = _re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,159}$")
    if not (isinstance(backup_id, str) and _BACKUP_ID_RE.match(backup_id) and ".." not in backup_id):
        return False
    from core.zip_guard import _DEVICE_NAMES
    return backup_id.split(".", 1)[0].lower() not in _DEVICE_NAMES      # ("NUL.zip" is a device on Windows)


def _is_skip_file(f: Path) -> bool:
    """True if *f* must never be treated as save/backup content — either
    its extension is in _BACKUP_SKIP_EXTENSIONS or its filename stem
    (without extension) matches _BACKUP_SKIP_FILENAME_STEMS."""
    return (f.suffix.lower() in _BACKUP_SKIP_EXTENSIONS
            or f.stem.lower() in _BACKUP_SKIP_FILENAME_STEMS)


def scan_relevant_save_mtimes(
    fs_paths: list[str] | list[Path],
    *,
    registry_paths: list[str] | None = None,
    chain_dirs: frozenset | None = None,
    stop_if_newer_than: float | None = None,
) -> tuple[bool, int, float]:
    """Light walk of backup-relevant saves: count + newest mtime.

    Returns ``(ok, entry_count, max_mtime)``. ``ok`` is False when a path
    cannot be inspected or when *stop_if_newer_than* is exceeded (early exit).
    Registry keys count as one entry each (via ``registry_last_write``).
    """
    from core.registry_saves import registry_last_write

    keep = chain_dirs if chain_dirs is not None else frozenset()
    eps = 1e-6
    count = 0
    max_mtime = 0.0
    threshold = stop_if_newer_than

    for rp in registry_paths or []:
        try:
            mtime = float(registry_last_write(rp) or 0.0)
        except Exception:
            logger.debug("Registry mtime read failed for %s, skipping", rp)
            continue
        if threshold is not None and mtime > threshold + eps:
            return False, count, max(max_mtime, mtime)
        max_mtime = max(max_mtime, mtime)
        count += 1

    for raw in fs_paths:
        try:
            sp = Path(raw) if not isinstance(raw, Path) else raw
            if sp.is_file():
                if _is_skip_file(sp):
                    continue
                mtime = sp.stat().st_mtime
                if threshold is not None and mtime > threshold + eps:
                    return False, count, max(max_mtime, mtime)
                max_mtime = max(max_mtime, mtime)
                count += 1
                continue
            if not sp.is_dir():
                continue
            for f in sp.rglob("*"):
                try:
                    if not f.is_file():
                        continue
                    if _is_skip_file(f):
                        continue
                    if _is_in_skipped_subdir(f, sp, keep):
                        continue
                    mtime = f.stat().st_mtime
                    if threshold is not None and mtime > threshold + eps:
                        return False, count, max(max_mtime, mtime)
                    max_mtime = max(max_mtime, mtime)
                    count += 1
                except OSError:
                    continue
        except OSError:
            return False, count, max_mtime
    return True, count, max_mtime


def save_folder_totals(root, game_id: str = "", excluded=None, skip_under=(), cancel=None,
                       max_files: int = 0, time_limit: float = 0.0) -> tuple[int, int, bool]:
    """``(files, bytes, cut_short)`` of what a backup of the save folder *root* would hold.

    The files relevant_save_files keeps (no asset or cache folder, no engine data - Ren'Py's own
    ``sync`` mirror, Unity's files -, no file of a type never backed up; the save chains declared
    for *game_id* spared, as the backup spares them), less:
      • the files the user unticked - *excluded*, names relative to *root*; with *game_id* the ones
        on the game's record are added (the file lists write an untick there at once);
      • any under *skip_under*: save folders of their own inside this one, counted on their own row.
    What the Add/Edit rows and the file lists show, so the count and the size on screen are the
    archive's. *cancel* (a threading.Event), *max_files* and *time_limit* (seconds) stop the walk
    early - then *cut_short* is True and the totals are what was counted so far."""
    import time as _time
    rels = {str(r).replace("\\", "/").casefold() for r in (excluded or ()) if r}
    if game_id:
        rels |= BackupManager._excluded_files_for(game_id).get(str(root).casefold(), set())
    keep = _declared_chain_dirs(game_id) if game_id else frozenset()
    skip_res = []
    for sp in skip_under or ():
        try:
            skip_res.append(Path(sp).resolve())
        except (OSError, ValueError):
            pass
    base = Path(root)
    start = _time.monotonic()
    files = size = 0
    for f in relevant_save_files(base, keep=keep):
        if cancel is not None and cancel.is_set():
            return files, size, True
        if rels:
            try:
                if str(f.relative_to(base)).replace("\\", "/").casefold() in rels:
                    continue
            except ValueError:
                pass
        if skip_res:
            try:
                fr = f.resolve()
                if any(_is_relative_to(fr, s) for s in skip_res):
                    continue
            except (OSError, ValueError):
                pass
        try:
            size += f.stat().st_size
        except OSError:
            continue
        files += 1
        if max_files and files >= max_files:
            return files, size, True
        if time_limit and files % 200 == 0 and _time.monotonic() - start > time_limit:
            return files, size, True
    return files, size, False


def relevant_save_files(root, chain: str = "", keep: frozenset | None = None):
    """The files under *root* that a backup of it would actually contain.

    The same two rules the backup content-walk applies, in one callable, so
    anything asking "what is in this save folder" gets the same answer the
    archive did. Without it a caller walking the folder itself sees shaders,
    audio and caches that were never backed up, and compares them against a
    manifest that excluded them.

    *chain* is the save chain declared for this folder, if any. It is passed
    through to the skip rule for the reason that rule already documents: a
    chain as ordinary as ``data/www/save`` crosses a directory that otherwise
    reads as game assets, and the user pointing at it wins over the general
    rule. Leaving it out here would exclude exactly the files the archive kept.
    *keep*, when given, is that set already made (a game's every chain: _declared_chain_dirs).
    """
    if keep is None:
        keep = frozenset(part.strip().lower()
                         for part in (chain or "").replace("\\", "/").split("/")
                         if part.strip())
    try:
        base = Path(root)
        if base.is_file():
            if not _is_skip_file(base):
                yield base
            return
        if not base.is_dir():
            return
        for f in base.rglob("*"):
            try:
                if not f.is_file():
                    continue
                if _is_skip_file(f) or _is_in_skipped_subdir(f, base, keep):
                    continue
                yield f
            except OSError:
                continue
    except OSError:
        return


def _is_in_skipped_subdir(f: Path, root: Path, keep: frozenset = frozenset()) -> bool:
    """True if any directory between *root* and *f* is a banned backup
    subdirectory (game assets, caches — see _BACKUP_SKIP_DIRS). Files whose
    relative position can't be computed are treated as skipped.

    *keep* holds the directory names on the save chain the user declared for
    this game. A chain as ordinary as "data/www/save" crosses a folder that
    normally reads as game assets, and dropping it would silently leave those
    saves out of the archive. The user pointed at that folder, so the chain
    wins over the general rule.
    """
    try:
        rel_parts = f.relative_to(root).parts
    except ValueError:
        return True
    if any(part.lower() in _BACKUP_SKIP_DIRS and part.lower() not in keep
           for part in rel_parts[:-1]):
        return True
    # Ren'Py's own mirror of the folder (<Ren'Py data folder>/<game>/sync) is a copy of what is
    # beside it: backing it up doubled every save. Unity's own files in a game's data folder
    # (Addressables catalogs, Analytics, caches, the I2 localization cache) are not saves at all.
    # By place, not by name - a "sync" or "Analytics" folder in any other game's saves is data.
    from core.skip_dirs import engine_data_between
    return engine_data_between(root, rel_parts)


def _registry_terms(lib_entry) -> list[str]:
    """The names a registry key may be matched against for a game (registry_saves.key_named_for_game): this PC's own
    record of it - its title, its exe's name (its folder's, for a generic or very short one), its appid. Nothing a
    backup says: the backup names the key, and cannot also vouch for it."""
    import re as _re
    from pathlib import PurePosixPath, PureWindowsPath
    from core.constants import match_slug
    from core.save_detector import GENERIC_EXE_STEMS
    terms = [lib_entry.name] if getattr(lib_entry, "name", "") else []
    exe = getattr(lib_entry, "exe_path", "") or ""
    if exe and "://" not in exe:
        p = PureWindowsPath(exe) if ("\\" in exe or ":" in exe) else PurePosixPath(exe)
        stem = p.stem
        if stem and stem.lower() not in GENERIC_EXE_STEMS and len(match_slug(stem.lower())) > 3:
            terms.append(stem)
        elif p.parent.name and p.parent.name.lower() not in GENERIC_EXE_STEMS:
            terms.append(p.parent.name)
    appid = str(getattr(lib_entry, "appid", "") or "")
    if appid:
        terms.append(_re.sub(r"^.*/", "", _re.sub(r"^.*?://", "", appid)))
    return terms


def _registry_key_norm(path_str: str) -> str:
    """A registry save path in one comparable form: no scheme, HKCU for
    HKEY_CURRENT_USER, backslashes, no trailing one, case folded."""
    body = path_str or ""
    if body.lower().startswith("registry:"):
        body = body[len("registry:"):]
    body = body.replace("/", "\\").strip().strip("\\")
    head, _, rest = body.partition("\\")
    if head.upper() == "HKEY_CURRENT_USER":
        head = "HKCU"
    return f"{head}\\{rest}".casefold()


def _library_entry(game_id: str):
    if not game_id:
        return None
    try:
        from core.library import get_library
        return get_library().get_by_id(game_id)
    except Exception:
        return None


def _declared_chain(game_id: str, save_path: str = "") -> str:
    """The save chain recorded for *save_path*, or the entry's own.

    Per path, because one game can hold two hand-added folders with different
    destinations; the single field is only the fallback for entries written
    before that was possible.
    """
    entry = _library_entry(game_id)
    if entry is None:
        return ""
    if save_path and hasattr(entry, "chain_for_path"):
        return entry.chain_for_path(save_path) or ""
    return getattr(entry, "save_chain", "") or ""


def _chain_parts(chain: str) -> list:
    return [s for s in (chain or "").replace("\\", "/").split("/") if s and s != "."]


def restore_arc_prefix(chosen: str, root: str, interior: str = "") -> list:
    """The leading archive components *chosen* already stands for.

    An archive unpacks ``<root>/<interior>/file``, where *root* is the name
    of the folder it was made from and *interior* is the structure inside
    it. A restore with no game in the library asks the user where to put
    that, and the picker opens ON the source folder — so the plainest
    gesture, pressing Save straight away, produced ``<source>/<source>/...``:
    a path inside a path.

    Returned is what to DROP, never a place to write:

      * *chosen* ends with the start of ``<root>/<interior>`` — it already
        IS that much of the tree, so drop what it names.
      * *chosen* ends with the start of *interior* alone: the user went to
        where the files belong rather than to a copy of the collection
        folder (``game_folder/www/saves``). Drop the root and that much,
        and a partial answer (``.../www``) completes to the rest.
      * neither — drop nothing. The whole folder lands inside, which is
        right for a Desktop and for any folder whose name says nothing
        about this archive. Guessing that it is the game's own directory is
        exactly the invention this must not make.

    Root-anchored is tried first, and the order carries weight: an archive
    whose interior is ``Save`` and whose source sits under a parent also
    called ``Save`` has to restore in place, not one level above it.
    """
    chosen_parts = _chain_parts(chosen)
    root_parts = _chain_parts(root)
    inner = _chain_parts(interior)
    if not chosen_parts or not root_parts:
        return []
    low = [c.casefold() for c in chosen_parts]
    for cand, whole in ((root_parts + inner, True), (inner, False)):
        if not cand:
            continue
        folded = [c.casefold() for c in cand]
        for k in range(min(len(low), len(folded)), 0, -1):
            if low[-k:] == folded[:k]:
                return cand[:k] if whole else root_parts + inner[:k]
    return []


def infer_arc_interior(names, root: str) -> str:
    """The folders every member under *root* shares, read off the archive.

    For an archive whose recorded chain is missing — a copy that came from
    another PC, whose sources and destinations are not on this one — the
    members still say what the folder looked like: ``<root>/www/save/a``,
    ``<root>/www/save/b`` share ``www/save``. Only directories count, never the
    file name, and members that share nothing give "" (nothing is guessed).
    """
    shared = None
    key = (root or "").casefold()
    for name in names:
        parts = _chain_parts(name)
        if len(parts) < 2 or parts[0].casefold() != key:
            continue
        dirs = parts[1:-1]
        if shared is None:
            shared = dirs
            continue
        n = 0
        while (n < len(shared) and n < len(dirs)
               and shared[n].casefold() == dirs[n].casefold()):
            n += 1
        shared = shared[:n]
        if not shared:
            break
    return "/".join(shared or [])


def strip_arc_prefix(arc_name: str, prefix: list) -> str:
    """*arc_name* with as much of *prefix* as it genuinely starts with cut.

    Matched per member and not per archive: a zip root can hold a file that
    does not follow the recorded chain, and cutting a fixed number of
    components off that one would take its folders with it. The file name
    itself is never a candidate, however far the prefix reaches.
    """
    parts = _chain_parts(arc_name)
    i = 0
    while (i < len(prefix) and i < len(parts) - 1
           and parts[i].casefold() == prefix[i].casefold()):
        i += 1
    return "/".join(parts[i:])


def _content_chains(save_paths: list, game_id: str) -> list:
    """For each save path, the declared chain when it really is INSIDE it.

    The test is the path itself — the chain has to exist under the folder —
    so a chain belonging to some other save location of the same game is not
    attached to this one.
    """
    out = []
    for path in save_paths:
        parts = _chain_parts(_declared_chain(game_id, path))
        if not parts:
            out.append("")
            continue
        try:
            out.append("/".join(parts) if (Path(path) / Path(*parts)).exists() else "")
        except (OSError, ValueError):
            out.append("")
    return out


def chain_destination(chain: str, game_id: str = "") -> Optional[Path]:
    """Where a chain's contents belong ON THIS MACHINE, or None.

    Two shapes, and the difference is the whole point:
      "AppData/Roaming/Studio/CODE"  → this machine's own profile. The chain
          carries no account name, so there is nothing to translate: the
          current user IS the answer.
      "www/save"                      → under the game's install folder, which
          means there has to be an executable on file to anchor it.
    """
    parts = _chain_parts(chain)
    if not parts:
        return None
    try:
        from core.manual_paths import profile_destination
        profile = profile_destination(chain)
    except Exception:
        profile = None
    if profile is not None:
        return profile
    exe = ""
    try:
        from core.library import get_library
        entry = get_library().get_by_id(game_id) if game_id else None
        exe = (getattr(entry, "exe_path", "") or "") if entry else ""
    except Exception:
        exe = ""
    if not exe:
        return None
    try:
        return Path(exe).parent.joinpath(*parts)
    except (OSError, ValueError):
        return None


def _declared_chain_dirs(game_id: str) -> frozenset:
    """Directory names on EVERY chain recorded for *game_id*, lowercased.

    All of them, not just the one that matches the path being walked: the set
    only ever spares a directory the user pointed at, and working out which
    chain belongs to which path here would buy nothing.
    """
    entry = _library_entry(game_id)
    if entry is None:
        return frozenset()
    try:
        chains = entry.all_chains() if hasattr(entry, "all_chains") \
            else [getattr(entry, "save_chain", "") or ""]
    except Exception:
        return frozenset()
    return frozenset(part.strip().lower()
                     for chain in chains
                     for part in (chain or "").replace("\\", "/").split("/")
                     if part.strip())

# Subdirectory names to skip entirely during backup (game assets, not saves).
# Shared with the save-path detector via core.skip_dirs; kept under the
# historical name here so existing importers (core.library, save_detector,
# ui.widgets.file_list_widget) are unaffected.
from core.skip_dirs import BACKUP_SKIP_DIRS as _BACKUP_SKIP_DIRS

logger = logging.getLogger(__name__)


def _say(key: str, **kwargs) -> str:
    """*key* in the user's language. The key itself when there is no running app
    to say it (the repair scripts import this module without one)."""
    try:
        return i18n.t(key, **kwargs)
    except Exception:
        return key


# ── Process freeze helpers (Windows-only) ────────────────────────────────────

def _set_process_suspended(pid: int, suspend: bool) -> bool:
    """Suspend (freeze) or resume a process by PID. Returns True on success.
    Uses the undocumented but stable NtSuspendProcess/NtResumeProcess on
    Windows, SIGSTOP/SIGCONT on POSIX."""
    try:
        if platform.system() == "Windows":
            import ctypes
            PROCESS_SUSPEND_RESUME = 0x0800
            kernel32 = ctypes.windll.kernel32
            ntdll = ctypes.windll.ntdll
            handle = kernel32.OpenProcess(PROCESS_SUSPEND_RESUME, False, pid)
            if not handle:
                return False
            try:
                nt_call = ntdll.NtSuspendProcess if suspend else ntdll.NtResumeProcess
                return nt_call(handle) == 0  # STATUS_SUCCESS
            finally:
                kernel32.CloseHandle(handle)
        else:
            import signal
            os.kill(pid, signal.SIGSTOP if suspend else signal.SIGCONT)
            return True
    except Exception as e:
        logger.warning(f"Could not {'suspend' if suspend else 'resume'} process {pid}: {e}")
        return False


# A suspended game is invisible as a problem: it simply stops responding, with
# nothing on screen to say why. restore_backup resumes it in a `finally`, which
# covers exceptions — but not the app being killed, nor the machine losing
# power, between the suspend and the resume. So the suspension is recorded on
# disk first and cleared after, and whatever is left over is undone at the next
# start. Identity is (pid, create_time), the same pair the monitor uses: a bare
# PID would eventually be reused and we would resume a stranger's process.
_FROZEN_MARKER = USER_DATA_DIR / "frozen_process.json"


def _mark_frozen(pid: int, exe_hint: str = "") -> bool:
    """Record the suspension. True when the process can be IDENTIFIED again.

    More than one way to prove it, because the strongest one is the one that
    can fail. create_time is the identity the monitor uses and stays first
    choice, but reading it goes through psutil — and when psutil is what
    failed, every psutil-derived fallback fails with it. So *exe_hint* comes
    from the CALLER, which already knows which game it is about to freeze and
    got that from the library rather than from the process table.

    The recorded name/exe are weaker than create_time and are only ever a
    fallback: a recycled PID belonging to an unrelated program will not match
    them, which is the one thing that has to hold. A recycled PID that happens
    to be running the SAME executable is not distinguishable this way, but
    resuming that one is harmless — it is the same program, and resume only
    decrements a suspend count it would then not have.

    Returns False when nothing identifying could be recorded at all, so the
    caller can decline to suspend rather than freeze something it would have
    no way to prove it may unfreeze.
    """
    create_time = 0.0
    name = exe = ""
    try:
        import psutil
        proc = psutil.Process(pid)
        try:
            create_time = float(proc.create_time())
        except Exception:
            pass
        try:
            name = (proc.name() or "").strip()
        except Exception:
            pass
        try:
            exe = (proc.exe() or "").strip()
        except Exception:
            # Reading another process's path can be refused outright; the
            # caller's hint is exactly the case this exists for.
            pass
    except Exception:
        pass
    if not exe:
        exe = (exe_hint or "").strip()
    if not (create_time or exe or name):
        logger.warning(
            f"Nothing identifies process {pid} — refusing to suspend a process "
            f"that could not be recognised again")
        return False
    try:
        _FROZEN_MARKER.parent.mkdir(parents=True, exist_ok=True)
        with open(_FROZEN_MARKER, "w", encoding="utf-8") as f:
            json.dump({"pid": pid, "create_time": create_time,
                       "name": name, "exe": exe,
                       "at": datetime.utcnow().isoformat()}, f)
            f.flush()
            os.fsync(f.fileno())     # the point is surviving a hard kill
        return True
    except Exception as e:
        logger.debug(f"Could not record the suspended process: {e}")
        return False


def _clear_frozen() -> None:
    try:
        _FROZEN_MARKER.unlink()
    except FileNotFoundError:
        pass
    except OSError as e:
        logger.debug(f"Could not clear the suspended-process marker: {e}")


def resume_orphaned_process() -> bool:
    """Resume a process left suspended by a previous run. Returns True if one
    was found and resumed. Safe to call unconditionally at startup."""
    if not _FROZEN_MARKER.exists():
        return False
    try:
        with open(_FROZEN_MARKER, encoding="utf-8") as f:
            rec = json.load(f)
        pid = int(rec.get("pid", 0))
        want_ct = float(rec.get("create_time", 0.0))
        want_exe = str(rec.get("exe", "") or "")
        want_name = str(rec.get("name", "") or "")
    except Exception as e:
        logger.debug(f"Unreadable suspended-process marker: {e}")
        _clear_frozen()
        return False

    resumed = False
    if pid > 0:
        # Default DENY, then look for a proof. The point of recording an
        # identity at all is that a PID on its own is meaningless by the next
        # boot, and NtResumeProcess decrements a suspend COUNT: resuming a
        # stranger's process silently undoes whatever a debugger or Task
        # Manager had deliberately done to it. So "I cannot prove this is the
        # process I froze" means "leave it alone".
        #
        # The proofs, strongest first. create_time is exact — it is the same
        # (pid, create_time) identity the monitor uses. Executable path is the
        # fallback for when create_time could not be read at freeze time, and
        # it still rules out the case that matters (the PID now belongs to
        # something else entirely). Name alone is last and weakest, used only
        # when neither of the others was recordable.
        same = False
        proof = ""
        try:
            import psutil
            proc = psutil.Process(pid)
            if want_ct:
                same = abs(proc.create_time() - want_ct) < 1.0
                proof = "create_time"
            elif want_exe:
                try:
                    live_exe = (proc.exe() or "").strip()
                except Exception:
                    live_exe = ""
                same = bool(live_exe) and _same_path(live_exe, want_exe)
                proof = "executable path"
            elif want_name:
                same = (proc.name() or "").strip().casefold() == want_name.casefold()
                proof = "process name"
        except Exception:
            same = False          # process gone, or unreadable — do not touch it
        if not same and not (want_ct or want_exe or want_name):
            logger.warning(
                f"Suspended-process marker for {pid} carries no identity — "
                f"cannot prove the PID was not recycled, leaving it alone")
        elif same:
            logger.info(f"Suspended process {pid} identified by its {proof}")
        if same:
            resumed = _resume_process(pid)
            logger.warning(
                f"Resumed process {pid}, left suspended by a previous run"
                if resumed else
                f"Could not resume process {pid} left suspended by a previous run")
    _clear_frozen()
    return resumed


def _same_path(a: str, b: str) -> bool:
    """Whether two executable paths name the same file, spelling aside."""
    try:
        return (os.path.normcase(os.path.normpath(os.path.abspath(a)))
                == os.path.normcase(os.path.normpath(os.path.abspath(b))))
    except (OSError, ValueError):
        return a.strip().casefold() == b.strip().casefold()


def _suspend_process(pid: int, exe_hint: str = "") -> bool:
    """Freeze *pid*, but only if the freeze can be proved undoable.

    *exe_hint* is the executable the CALLER believes this pid is running —
    the library entry's path, not something read back out of the process
    table — so the identity survives psutil being unable to answer.

    A suspension that cannot be attributed later is refused outright rather
    than performed and hoped over: the marker exists so a crash between
    suspend and resume leaves a game that can be unfrozen at the next start,
    and a marker with no identity in it cannot do that. A game left running
    is a far better outcome than a game left frozen with nothing able to
    prove it is ours to thaw.
    """
    if not _mark_frozen(pid, exe_hint):
        return False
    ok = _set_process_suspended(pid, True)
    if not ok:
        _clear_frozen()      # never suspended, nothing to undo later
    return ok


def _resume_process(pid: int) -> bool:
    ok = _set_process_suspended(pid, False)
    _clear_frozen()
    return ok


from core import is_relative_to as _is_relative_to, atomic_replace as _atomic_replace


# Entries directly under a profile ROOT that are not somebody's account:
# ``C:\Users\Public\Documents`` is the same shared folder on every Windows
# machine, present under the current user's name nowhere. Without this the
# gate below reads "Public" as "another person" and drops a perfectly valid
# save path from the restore.
_SHARED_PROFILE_NAMES = frozenset({
    "public", "default", "default user", "defaultuser0", "all users",
    "shared",
})


def _substitute_profile_user_candidates(path_str: str, new_user: str) -> list[str]:
    """If *path_str* looks like a per-user profile path — Windows
    ``...\\Users\\<name>\\...``, macOS ``/Users/<name>/...`` or Linux
    ``/home/<name>/...`` — return the path variants with the account-name
    segment replaced by *new_user*, one candidate PER marker position.

    Every ``users``/``home`` segment is tried (not just the first): a path
    can contain more than one — e.g. a foreign profile nested under a
    local one — and only the caller can tell which substitution actually
    exists on this machine. Positions already followed by *new_user* are
    skipped. Empty list = nothing to substitute.

    Used to make a backup's save_paths from another PC/account usable on
    this one: the directory structure under the profile is almost always
    identical between machines — only the account name differs.
    """
    try:
        parts = list(Path(path_str).parts)
    except (OSError, ValueError):
        return []
    candidates: list[str] = []
    for i, part in enumerate(parts[:-1]):
        if part.strip("\\/").lower() in ("users", "home"):
            if parts[i + 1] == new_user:
                continue  # this segment already uses the current user
            new_parts = parts.copy()
            new_parts[i + 1] = new_user
            try:
                candidates.append(str(Path(*new_parts)))
            except Exception:
                continue
    return candidates


def _is_foreign_user_path(path_str: str, current_user: str) -> bool:
    """True if *path_str* contains a Windows ``Users\\<name>``, macOS
    ``/Users/<name>``, or Linux ``/home/<name>`` segment where <name> is
    NOT *current_user*.

    Used as a hard safety gate in restore_backup(): if path resolution
    (same-machine check, username substitution, fresh re-detection) all
    fail to fix such a path, it must never be used as an extraction
    target. ``Path.mkdir(parents=True)`` will happily fabricate a fake
    ``C:\\Users\\OldUser\\AppData\\...`` tree that doesn't correspond to
    any real account on this PC — the write "succeeds" with no error, but
    the actual game (reading from the real current user's profile) never
    sees the restored files. That silent-success-but-nothing-happened
    outcome is worse than a clear failure.
    """
    # A path inside the current user's OWN home can never be a foreign
    # profile, no matter what Users/<name> segments appear higher up
    # (relocated or nested profiles) — resolution may legitimately have
    # just produced such a path, and the marker scan below would misread
    # its first Users segment.
    try:
        if _is_relative_to(Path(path_str).resolve(), Path.home().resolve()):
            return False
    except (OSError, ValueError):
        pass
    try:
        parts = list(Path(path_str).parts)
    except (OSError, ValueError):
        return False
    # EVERY users/home position is examined, and ANY one naming a different
    # account makes the path foreign. This is the same "a path can contain
    # more than one" reasoning _substitute_profile_user_candidates is built
    # on, and the two have to agree: returning on the FIRST match cleared
    # ``/mnt/backup/home/<me>/nested_recovery/home/OldUser/.config/Game`` as
    # safe, because the first ``home`` happened to be the current user and
    # the genuinely foreign one further down was never looked at. Safe means
    # every occurrence agrees, not that the first one does.
    want = (current_user or "").strip().casefold()
    for i, part in enumerate(parts[:-1]):
        if part.strip("\\/").lower() not in ("users", "home"):
            continue
        name = parts[i + 1].strip("\\/").casefold()
        if name in _SHARED_PROFILE_NAMES:
            continue        # not an account - the same folder on every machine
        if name != want:
            return True
    return False


def _names_for_row(given, library_history, current: str) -> list:
    """The name_history a new row is written with (see BackupEntry.name_history)."""
    from core.library import reference_history
    return reference_history(given, library_history, current=current)


@dataclass
class BackupEntry:
    game_id: str
    game_name: str
    backup_id: str
    created_at: str           # ISO datetime
    machine_id: str
    save_paths: list[str]
    zip_path: str
    size_bytes: int = 0
    note: str = ""
    cloud_metadata: dict = field(default_factory=dict)
    origin: str = "local"     # "local", "onedrive", "google_drive", "dropbox", etc.
    # The game's exe_path at the moment this backup was created. Lets a
    # cross-machine restore recognise a save_path that's simply "some
    # subfolder under the install directory" (rather than a per-user
    # profile path) and rebase it onto THIS machine's actual install
    # location — different drive letter, different parent folder
    # entirely, doesn't matter — instead of only handling the Users/home
    # substitution case. See _resolve_cross_machine_paths's install-
    # relative tier.
    exe_path: str = ""
    # Each save_path expressed RELATIVE to the game's install folder ("" when
    # it isn't under it — a profile path, say). Parallel to save_paths.
    #
    # The install-relative tier can normally derive this at restore time by
    # subtracting exe_path from save_paths. Recording it removes the
    # dependency on that: a backup taken while the game had no executable on
    # file (a save folder registered by hand, before the game itself turned
    # up) carries no exe_path to subtract, and its saves would otherwise be
    # unrestorable on another machine even though the destination — "www/save
    # under the game" — is perfectly well known. Old index files simply lack
    # the field and fall back to the derivation.
    save_chains: list[str] = field(default_factory=list)
    # Each save_path's chain INSIDE it — the structure the folder reproduces,
    # which is where those files belong. Parallel to save_paths, "" when there
    # is none.
    #
    # Different from save_chains, and deliberately a separate field: there the
    # chain says where the save path sits relative to the game, here it says
    # what the save path CONTAINS. A folder handed over by hand is the second
    # kind — "<Title>/AppData/Roaming/Studio/CODE" is a copy of a destination,
    # not a location under an install folder — and without this the
    # destination is known to the library and to nobody else, so a restore
    # can only put the files back where they were copied from.
    content_chains: list[str] = field(default_factory=list)
    # The game's own name_history (core.library.GameEntry.name_history) as the
    # index carries it — a REFERENCE, never the name shown. game_name is always
    # the current title; this is what still ties the row to the same game for
    # anything that only knows it by an earlier name (another machine's
    # library, a fresh install about to pull the saves down). Absent from
    # older index files.
    name_history: list[str] = field(default_factory=list)
    # Integrity check state. Absent from older index files, which is exactly
    # what "" means: never checked. from_dict drops unknown keys, so adding
    # these does not invalidate an existing index.
    #   ""        never checked
    #   "ok"      archive opens, every member's CRC is good, manifest matches
    #   "missing" the zip is gone
    #   "corrupt" not a zip, or a member fails its CRC
    #   "changed" archive is intact but its contents no longer match the
    #             manifest recorded when the backup was made
    verify_state: str = ""
    verify_at: str = ""       # ISO datetime of the last check
    verify_detail: str = ""   # short reason when not "ok"
    # When this backup will expire on age alone, stamped by _enforce_limits
    # at the same moment it already computes exactly that (see that
    # method's own comment): "" when this backup is currently protected by
    # min_kept_backups and so has no expiry at all. Exists so the periodic
    # retention sweep (_maybe_run_backup_retention_sweep) can be a cheap
    # scan for "is this date in the past" across the whole index instead of
    # re-deriving every game's protected/unprotected split from scratch on
    # every run — see FINDINGS/session notes on why that per-game
    # re-derivation, multiplied across a whole library on a timer, was the
    # thing worth avoiding. Absent from older index files, which is exactly
    # what "" means here too: not yet computed, treated as protected until
    # the next _enforce_limits run (this game's next backup, or the next
    # daily sweep) stamps it for real.
    planned_deletion: str = ""

    def chain_for(self, save_path: str) -> str:
        """The install-relative chain recorded for *save_path*, if any."""
        try:
            return self.save_chains[self.save_paths.index(save_path)]
        except (ValueError, IndexError, TypeError):
            return ""

    def content_chain_for(self, save_path: str) -> str:
        """The chain that lives INSIDE *save_path*, if any."""
        try:
            return self.content_chains[self.save_paths.index(save_path)]
        except (ValueError, IndexError, TypeError):
            return ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "BackupEntry":
        d = dict(d)
        if "former_names" in d:          # an early spelling of name_history
            d.setdefault("name_history", d["former_names"])
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})

    @property
    def created_dt(self) -> datetime:
        try:
            dt = datetime.fromisoformat(self.created_at)
            # Normalise to naive UTC so comparisons with other naive-UTC
            # timestamps are consistent regardless of the local timezone.
            if dt.tzinfo is not None:
                dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
            return dt
        except (ValueError, TypeError):
            return datetime.min

    @property
    def size_human(self) -> str:
        from core import fmt_size
        return fmt_size(self.size_bytes)


@dataclass
class RestoreResult:
    """Outcome of a restore_backup() call."""
    success: bool
    restored: list[str] = field(default_factory=list)   # files written
    skipped: list[str] = field(default_factory=list)     # identical, not touched
    failed: list[str] = field(default_factory=list)      # could not write (locked, etc.)
    errors: list[str] = field(default_factory=list)      # error messages per failed file
    process_frozen: bool = False                          # True if game was suspended
    # True when NONE of the backup's save_paths could be resolved to a real
    # location on this machine (see restore_backup's foreign-path guard) and
    # files were written to an internal SaveSync export folder instead of
    # the game's actual save location. success can still be True (the write
    # itself succeeded) — this field is what tells the caller/UI the restore
    # did NOT reach the game and needs the user to fix the save path.
    used_fallback_dir: str = ""
    # Members left out on purpose: programs and scripts (no save is one), and
    # files that would land outside the game's save folders. Not "failed" -
    # a retry would only leave them out again.
    refused: list[str] = field(default_factory=list)


class BackupManager(QObject):
    backup_created = Signal(object)   # BackupEntry
    backup_restored = Signal(str)     # game_id
    # A restore refused an archive, or left files of it out, for safety:
    # (game name, what to tell the player - already in their language).
    # Emitted from the restore's own thread; every route that restores is
    # covered by the one connection in the main window.
    restore_blocked = Signal(str, str)
    backup_deleted = Signal(str)      # backup_id
    # Startup zip-existence sweep failed after retries (GUI should notify).
    index_validation_failed = Signal(str)
    # A later retry succeeded after a failure had been reported.
    index_validation_recovered = Signal()

    # Cap per game for the deleted-ids tombstone list (newest kept)
    _MAX_TOMBSTONES_PER_GAME = 200

    def __init__(self):
        super().__init__()
        self._index: list[BackupEntry] = []
        # Tombstones: backup_ids deliberately removed on THIS machine
        # (manual delete or local limit pruning). Consulted by sync so a
        # pruned backup is never re-downloaded from the provider — that
        # download/prune/download loop is what made every sync report
        # uploads+downloads even with completely unchanged data.
        self._deleted_ids: dict[str, list[str]] = self._load_deleted_ids()
        self._last_validation_error: str = ""
        # game_id → epoch seconds of the last restore THIS process finished for
        # it. In memory on purpose: it only answers "did the player restore a
        # moment ago" (see note_restore), and forgetting it across a restart
        # errs towards taking the safety copy, never towards skipping one.
        self._restore_stamps: dict[str, float] = {}
        self._load_all_indexes()
        # The zip-existence sweep is NOT run here. It used to start its own
        # retrying background thread on every launch, touching hundreds of
        # files to answer a question that only changes when backups are
        # deleted — and this class already knows when that happens. It is a
        # data-integrity check like the others now, run from
        # core.self_checks: automatically on the user's schedule, or on
        # demand from the Backups page.

    # ── Deleted-backup tombstones ────────────────────────────────────────────

    @staticmethod
    def _deleted_ids_path() -> Path:
        return BACKUP_DIR / "deleted_backups.json"

    def _load_deleted_ids(self) -> dict[str, list[str]]:
        try:
            p = self._deleted_ids_path()
            with open(p, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return {str(k): [str(b) for b in v] for k, v in data.items()
                        if isinstance(v, list)}
        except FileNotFoundError:
            pass
        except Exception as e:
            logger.warning(f"Could not load deleted-backups tombstones: {e}")
        return {}

    def _save_deleted_ids(self):
        try:
            p = self._deleted_ids_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            with _index_lock:
                data = dict(self._deleted_ids)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            _atomic_replace(tmp, p)
        except Exception as e:
            logger.warning(f"Could not save deleted-backups tombstones: {e}")

    def _record_deleted(self, game_id: str, backup_ids):
        if not backup_ids:
            return
        with _index_lock:
            lst = self._deleted_ids.setdefault(game_id, [])
            for bid in backup_ids:
                if bid not in lst:
                    lst.append(bid)
            if len(lst) > self._MAX_TOMBSTONES_PER_GAME:
                self._deleted_ids[game_id] = lst[-self._MAX_TOMBSTONES_PER_GAME:]
        self._save_deleted_ids()

    def get_deleted_backup_ids(self, game_id: str) -> set[str]:
        """Backup ids deliberately deleted on this machine (see __init__)."""
        with _index_lock:
            return set(self._deleted_ids.get(game_id, []))

    # ── Per-game index I/O ──────────────────────────────────────────────────

    @staticmethod
    def _game_index_path(game_folder: str) -> Path:
        return BACKUP_DIR / game_folder / "index.json"

    def _game_folder_for_entry(self, entry: BackupEntry) -> str:
        """Derive the game subfolder name from an entry's zip_path."""
        zp = Path(entry.zip_path)
        if zp.parent != BACKUP_DIR and zp.parent.parent == BACKUP_DIR:
            return zp.parent.name
        return get_install_folder_name(
            entry.save_paths[0] if entry.save_paths else "", entry.game_name
        )

    def _load_all_indexes(self):
        """Scan all game subdirectories for their index.json files."""
        entries: list[BackupEntry] = []
        if not BACKUP_DIR.exists():
            with _index_lock:
                self._index = entries
            return

        # Load per-game indexes from subdirectories
        for sub in sorted(BACKUP_DIR.iterdir()):
            if not sub.is_dir():
                continue
            idx_path = sub / "index.json"
            if not idx_path.exists():
                continue
            try:
                with open(idx_path, encoding="utf-8") as f:
                    data = json.load(f)
                for d in data:
                    try:
                        entries.append(BackupEntry.from_dict(d))
                    except (TypeError, KeyError) as e:
                        logger.warning(f"Skipping corrupt entry in {idx_path}: {e}")
            except Exception as e:
                logger.error(f"Index load error for {idx_path}: {e}")

        # Legacy: migrate old global index.json if it exists
        old_global = BACKUP_DIR / "index.json"
        if old_global.exists():
            try:
                existing_ids = {e.backup_id for e in entries}
                with open(old_global, encoding="utf-8") as f:
                    data = json.load(f)
                migrated = 0
                for d in data:
                    try:
                        e = BackupEntry.from_dict(d)
                        if e.backup_id not in existing_ids:
                            entries.append(e)
                            migrated += 1
                    except (TypeError, KeyError):
                        pass
                if migrated:
                    logger.info(f"Migrated {migrated} entries from legacy global index")
                # Remove legacy file after migration
                old_global.unlink(missing_ok=True)
            except Exception as e:
                logger.warning(f"Legacy index migration failed: {e}")

        with _index_lock:
            self._index = entries
        # Validation runs in _background_validate_index (or on demand).

    def last_validation_error(self) -> str:
        """Empty when the last completed validation attempt succeeded."""
        return self._last_validation_error

    def validate_index_zips(self) -> tuple[list[str], str]:
        """Drop index entries whose zip is gone. ``(removed_ids, error)``.

        One of the checks in core.self_checks — see __init__ for why it no
        longer runs on its own at startup. Never raises: a failure is
        returned as *error* so the runner can report it next to the others,
        and the index stays usable either way.

        The removed ids are RETURNED rather than announced: this runs on the
        checks' worker thread, and ``backup_deleted`` has GUI-thread
        subscribers that rebuild lists, so the caller emits.
        """
        try:
            removed = self._validate_index()
        except Exception as e:
            self._last_validation_error = str(e)[:200]
            logger.error("Backup index validation failed: %s", e)
            try:
                self.index_validation_failed.emit(self._last_validation_error)
            except RuntimeError:
                pass
            return [], self._last_validation_error

        recovered = bool(self._last_validation_error)
        self._last_validation_error = ""
        if recovered:
            try:
                self.index_validation_recovered.emit()
            except RuntimeError:
                pass
        return removed, ""

    def _validate_index(self) -> list[str]:
        """Remove entries whose zip file no longer exists on disk."""
        removed: list[str] = []
        affected_games: set[str] = set()
        with _index_lock:
            valid = []
            for entry in self._index:
                try:
                    exists = Path(entry.zip_path).exists()
                except OSError as e:
                    # Transient IO (locked volume, network share blip): keep
                    # the entry and continue — do not abort the whole sweep.
                    logger.warning(
                        f"Backup index: could not stat {entry.backup_id}: {e}"
                    )
                    valid.append(entry)
                    continue
                if exists:
                    valid.append(entry)
                else:
                    removed.append(entry.backup_id)
                    affected_games.add(entry.game_id)
            if removed:
                self._index = valid
        if removed:
            for gid in affected_games:
                self._save_game_index(gid)
            for bid in removed:
                logger.info(f"Backup index: removed stale entry {bid} (zip missing)")
        return removed

    def import_backup(self, entry: BackupEntry, zip_data: bytes = b"", *,
                      source_path=None) -> bool:
        """Import a backup ZIP downloaded from cloud into the local backup dir.

        Writes the zip to the standard backup path, adds the entry to the
        index.  Returns True on success.

        *source_path*: a zip already on this machine (a P2P download) given
        instead of *zip_data*. It is MOVED into place, not read into memory and
        written again: a large archive then costs no second copy, in RAM or on
        disk, and the download is not left behind to be deleted afterwards. If
        the import fails, it is put back where it was.
        """
        if not is_safe_backup_id(entry.backup_id):
            logger.warning(f"Imported backup refused: its id is not a safe file name ({entry.backup_id!r})")
            return False
        # Derive folder name: prefer current library entry's computed_folder_name
        # so that backups from another machine (with stale save_paths) are still
        # stored under the correct local game folder.
        try:
            from core.library import get_library as _get_lib
            _lib_e = _get_lib().get_by_id(entry.game_id)
            if _lib_e:
                game_folder = get_install_folder_name(
                    _lib_e.exe_path or "", _lib_e.name,
                    _lib_e.id, _lib_e.computed_folder_name
                )
            else:
                game_folder = get_install_folder_name(
                    "", entry.game_name, entry.game_id, None
                )
        except Exception:
            game_folder = get_install_folder_name(
                entry.save_paths[0] if entry.save_paths else "", entry.game_name
            )
        dest_dir = BACKUP_DIR / game_folder
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_path = dest_dir / f"{entry.backup_id}.zip"

        tmp = dest_path.with_suffix(".tmp")
        try:
            if source_path is not None:
                shutil.move(str(source_path), str(tmp))
            else:
                tmp.write_bytes(zip_data)
            tmp.replace(dest_path)
        except Exception as e:
            logger.error(f"Failed to write imported backup {entry.backup_id}: {e}")
            if source_path is not None and tmp.exists() and not Path(source_path).exists():
                # The download is the only copy there is: give it back.
                try:
                    shutil.move(str(tmp), str(source_path))
                except Exception:
                    logger.error(f"Could not put the download back: it is at {tmp}")
            return False

        # Every field, and not a list of them. save_chains and
        # content_chains were absent from that list, so an archive that
        # arrived by sync lost its DESTINATION on the way in: its source
        # folders survived, because those ride in cloud_metadata, and where
        # the files go back did not — and an archive whose entry predates
        # orphan_dest_map is read positionally off exactly those two fields.
        # A synced archive with no trace of its destination is what that
        # looks like from the outside. Enumerating is how it rotted, and
        # the next field added would have gone the same way.
        imported = BackupEntry.from_dict(entry.to_dict())
        imported.zip_path = str(dest_path)
        imported.size_bytes = dest_path.stat().st_size
        # The one thing deliberately NOT carried over: an integrity result
        # describes a file on the machine that ran the check, and this is a
        # different file. Unchecked is the truth about it until it is.
        imported.verify_state = ""
        imported.verify_at = ""
        imported.verify_detail = ""
        migrated = False
        with _index_lock:
            existing = next((b for b in self._index
                             if b.backup_id == imported.backup_id), None)
            if existing is not None:
                # Already imported. If filed under another machine's game_id,
                # migrate it — and every entry in the same storage folder — to
                # the local id, so get_backups_for_game(local_id) finds
                # cross-PC backups imported before the sync-time re-stamp.
                # (Whole folder at once: one per-folder index file.)
                if existing.game_id != imported.game_id:
                    target_folder = self._game_folder_for_entry(existing)
                    for b in self._index:
                        if (b.game_id != imported.game_id
                                and self._game_folder_for_entry(b) == target_folder):
                            b.game_id = imported.game_id
                    migrated = True
                had_tombstone = False
            else:
                self._index.append(imported)
                # An explicit re-import (e.g. restore of a cloud-only backup)
                # overrides a previous local deletion — drop the tombstone.
                lst = self._deleted_ids.get(imported.game_id)
                had_tombstone = bool(lst and imported.backup_id in lst)
                if had_tombstone:
                    lst.remove(imported.backup_id)
        if existing is not None:
            if migrated:
                self._save_game_index(imported.game_id)
                logger.info(
                    f"Re-filed imported backup {imported.backup_id} under local "
                    f"game_id {imported.game_id}"
                )
            return True
        if had_tombstone:
            self._save_deleted_ids()
        # What just came off a provider is checked before it is trusted: the
        # state recorded above says "unchecked" on purpose (a verdict from the
        # machine that made it describes a different file), and it would stay
        # that way until the next sweep.
        self._verify_on_arrival(imported.backup_id)
        self._save_game_index(imported.game_id)
        self.backup_created.emit(imported)
        logger.info(f"Imported cloud backup: {imported.backup_id} ({imported.size_human})")
        return True

    def _verify_on_arrival(self, backup_id: str) -> None:
        """Integrity-check one backup the moment it enters the index (created
        here, or downloaded). In memory only — the caller's own index write
        carries the result. Never raises: a failed check is a state on the
        entry ("corrupt", "missing"), and the backup itself must still land."""
        try:
            self.verify_backup(backup_id, deep=False, persist=False,
                               repair_legacy=False)
        except Exception:
            logger.debug(f"Arrival check failed for {backup_id}", exc_info=True)

    def _save_game_index(self, game_id: str, _folder_hint: str = "",
                         mark_unpublished: bool = True):
        """Save index.json for the backup folder that *game_id* uses.

        *mark_unpublished*: every write here changes what the index says, so
        by default it also records that the provider has not been told. The
        bookkeeping that records publication ITSELF passes False — otherwise
        writing "we published this" would mean "we have something to
        publish", forever.

        The file is per folder name, not per UUID: a game re-added from the
        overlay gets a new id but the same install-folder name, and writing
        only that id's rows used to wipe every earlier id out of the index
        while leaving the zip files on disk — invisible to restore. So every
        entry whose zip lives in the folder is persisted, whatever its
        game_id.

        If nothing at all remains in the folder, removes the index.json and
        the empty folder. *_folder_hint* is used when *game_id* itself has no
        rows left (can't derive the folder from a zip_path).
        """
        with _index_lock:
            own = [b for b in self._index if b.game_id == game_id]
            folder = ""
            if own:
                # Use the NEWEST entry, not the first loaded: after a folder
                # rename the oldest entry may still point at the old folder,
                # and deriving the folder from it used to write the index to
                # the old folder — silently dropping the freshly-created
                # backups in the new one.
                folder = self._game_folder_for_entry(
                    max(own, key=lambda b: b.created_dt)
                )
            elif _folder_hint:
                folder = _folder_hint
            if not folder:
                return
            if mark_unpublished:
                for b in self._index:
                    if b.game_id == game_id:
                        meta = dict(b.cloud_metadata or {})
                        if not meta.get(self.INDEX_PUBLISH_KEY):
                            meta[self.INDEX_PUBLISH_KEY] = True
                            b.cloud_metadata = meta
        self._write_folder_index(folder, game_id)
        self._refresh_game_card(folder, game_id)

    def _refresh_game_card(self, folder: str, game_id: str) -> None:
        """Keep the game's card (core.archive_games) beside its saves current: every write of a library game's
        index brings it up to date, so it is there - and says what the library said - whenever the game later
        leaves the library. Written only when it changed; an archive no library game owns is left alone (its
        card is edited from the Library's "Not installed" view)."""
        if not folder or not game_id or not self._game_index_path(folder).exists():
            return
        try:
            from core.library import get_library
            entry = get_library().get_by_id(game_id)
            if entry is None:
                return
            from core.archive_games import write_from_library
            write_from_library(folder, entry)
        except Exception:
            logger.debug(f"Game card not refreshed for {folder}", exc_info=True)

    def archive_folder_for_game(self, game_id: str) -> str:
        """The backup folder *game_id*'s saves are filed in now - its newest backup's - or "" with none."""
        with _index_lock:
            own = [b for b in self._index if b.game_id == game_id]
            if not own:
                return ""
            return self._game_folder_for_entry(max(own, key=lambda b: b.created_dt))

    def archive_rows(self) -> list[tuple]:
        """``(game_id, created_dt, game_name, exe_path, name_history, folder, save_paths, origin)`` of every backup:
        the few fields a listing of archived games reads (core.archive_games), without the deep copies of
        get_all_backups. *origin* is "local" only for a backup made on this machine (a download is stamped with
        its provider, a friend's with "p2p")."""
        with _index_lock:
            return [(b.game_id, b.created_dt, b.game_name or "", b.exe_path or "",
                     list(b.name_history or []), self._game_folder_for_entry(b), list(b.save_paths or []),
                     b.origin or "local")
                    for b in self._index if b.game_id]

    def archive_folders_for_game(self, game_id: str) -> list[str]:
        """Every backup folder holding one of *game_id*'s backups (after a rename there can be more than one)."""
        with _index_lock:
            return sorted({self._game_folder_for_entry(b) for b in self._index if b.game_id == game_id} - {""})

    def archive_backup_count(self, folder: str) -> int:
        """How many backups are filed in *folder* on this machine."""
        with _index_lock:
            return sum(1 for b in self._index if self._game_folder_for_entry(b) == folder)

    def delete_archive(self, folder: str) -> int:
        """Delete everything this machine keeps in the backup folder *folder*: every backup filed there, whatever
        its game_id (a game's older ids live in its folder too), their index and the game's card
        (core.archive_games). How many backups went.

        This machine's copies only, as delete_backup: the provider's are left alone - the two sides are never
        deleted together - and each one is tombstoned, so a sync does not bring it back."""
        if not folder:
            return 0
        with _index_lock:
            rows = [b for b in self._index if self._game_folder_for_entry(b) == folder]
        by_game: dict[str, list] = {}
        for b in rows:
            try:
                Path(b.zip_path).unlink(missing_ok=True)
            except OSError as e:
                logger.warning(f"Could not delete {b.zip_path}: {e}")
            by_game.setdefault(b.game_id, []).append(b.backup_id)
        gone = {b.backup_id for b in rows}
        with _index_lock:
            self._index = [b for b in self._index if b.backup_id not in gone]
        self._write_folder_index(folder)       # nothing left: the index, the card and the folder go
        for gid, bids in by_game.items():
            self._record_deleted(gid, bids)
        for bid in gone:
            self.backup_deleted.emit(bid)
        logger.info(f"Archive {folder!r} deleted on this machine: {len(gone)} backup(s)")
        return len(gone)

    def _write_folder_index(self, folder: str, game_id: str = ""):
        """Write (or, when nothing is left in it, remove) one backup folder's
        index.json: every entry whose zip lives there, whatever its game_id."""
        with _index_lock:
            folder_entries = [
                b for b in self._index
                if self._game_folder_for_entry(b) == folder
            ]

        if not folder_entries:
            idx_path = self._game_index_path(folder)
            try:
                idx_path.unlink(missing_ok=True)
                # The game's card goes with the last of its saves: nothing of it is archived any more
                # (core.archive_games).
                from core.archive_games import remove_card
                remove_card(folder)
                if idx_path.parent != BACKUP_DIR and idx_path.parent.exists():
                    if not any(idx_path.parent.iterdir()):
                        idx_path.parent.rmdir()
            except Exception:
                pass
            return

        idx_path = self._game_index_path(folder)
        idx_path.parent.mkdir(parents=True, exist_ok=True)

        try:
            data = [b.to_dict() for b in folder_entries]
            tmp_path = idx_path.with_suffix(".tmp")
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            _atomic_replace(tmp_path, idx_path)
        except Exception as e:
            logger.error(f"Game index save error for {game_id or folder}: {e}")

    def _save_folder_indexes(self, folders):
        """Write index.json for just these backup folders, and not flag them.

        A relocation touches the folder a game's zips came from and the one they
        went to — never the rest of the library. _save_index() rewrites every
        game's index, one file each with a scan of every row in between, which
        is what froze the window for seconds when a rename was saved from the
        edit panel of a large library."""
        for folder in dict.fromkeys(f for f in folders if f):
            self._write_folder_index(folder)

    def _save_index(self, mark_unpublished: bool = True):
        """Save all per-game index files. Used after bulk operations.

        *mark_unpublished* is passed straight to _save_game_index; a caller
        that only relocated files (nothing the provider needs to be told)
        passes False so the whole library is not flagged for republishing.
        """
        game_ids: set[str] = set()
        with _index_lock:
            for b in self._index:
                game_ids.add(b.game_id)
        for gid in game_ids:
            self._save_game_index(gid, mark_unpublished=mark_unpublished)

    @staticmethod
    def _file_fingerprint(path: Path, prev_fp: str = "") -> str:
        """Per-file fingerprint ``size|mtime|sha256``. The content hash means a
        file rewritten with identical bytes but a fresh mtime is NOT counted as
        a change — the mtime-only false positive that produced redundant
        backups. *prev_fp* is this file's fingerprint from the previous backup:
        when its size and mtime still match, the stored content hash is reused
        instead of re-reading the file, so unchanged files are never hashed."""
        import hashlib
        st = path.stat()
        size_mtime = f"{st.st_size}|{st.st_mtime:.6f}"
        if prev_fp:
            parts = prev_fp.split("|")
            if len(parts) == 3 and parts[2] and f"{parts[0]}|{parts[1]}" == size_mtime:
                return prev_fp          # fast path: size+mtime unchanged
        try:
            h = hashlib.sha256()
            with open(path, "rb") as fh:
                for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                    h.update(chunk)
            return f"{size_mtime}|{h.hexdigest()}"
        except OSError:
            return f"{size_mtime}|"      # unreadable → empty content hash

    @staticmethod
    def _manifest_max_mtime(manifest: dict) -> float:
        """Newest mtime recorded in fingerprint values (``size|mtime|…``)."""
        mx = 0.0
        for fp in (manifest or {}).values():
            parts = str(fp).split("|")
            if len(parts) >= 2:
                try:
                    mx = max(mx, float(parts[1]))
                except ValueError:
                    pass
        return mx

    def _saves_unchanged_by_mtime(
        self,
        valid_paths: list,
        valid_reg: list,
        chain_dirs,
        max_prev_mtime: float,
        expected_count: int,
    ) -> bool:
        """True when a light mtime/count scan matches the previous backup.

        Used as a preflight before ``_collect_save_files`` / ``_build_manifest``
        so Backup Tutti can skip games that clearly have not been touched.
        A newer mtime or a different entry count falls through to the full
        content-hash path (same-bytes rewrite with a fresh mtime still needs
        that path to avoid a false "changed").
        """
        if max_prev_mtime <= 0:
            return False
        ok, count, _ = scan_relevant_save_mtimes(
            [str(p) for p in valid_paths],
            registry_paths=list(valid_reg),
            chain_dirs=chain_dirs or frozenset(),
            stop_if_newer_than=max_prev_mtime,
        )
        if not ok:
            return False
        return count == int(expected_count or 0)

    def is_backup_current(
        self,
        game_id: str,
        save_paths: list[str],
        *,
        excluded_paths: list[str] | None = None,
        force: bool = False,
    ) -> bool:
        """True when the newest local backup already matches saves by mtime/count.

        Cheap preflight for SyncWorker so a second create_backup walk is skipped
        when nothing changed since the last backup.
        """
        if force or not save_paths:
            return False
        recent = self.get_backups_for_game(game_id)
        if not recent:
            return False
        prev_meta = recent[0].cloud_metadata or {}
        prev_manifest = prev_meta.get("file_manifest") or {}
        if not prev_manifest:
            return False
        max_prev = prev_meta.get("saves_max_mtime")
        try:
            max_prev = float(max_prev) if max_prev is not None else 0.0
        except (TypeError, ValueError):
            max_prev = 0.0
        if max_prev <= 0:
            max_prev = self._manifest_max_mtime(prev_manifest)
        expected = prev_meta.get("saves_entry_count")
        if expected is None:
            expected = len(prev_manifest)
        if max_prev <= 0:
            return False

        from core.registry_saves import is_registry_path, registry_key_exists
        excluded = set(excluded_paths or [])
        paths = [p for p in save_paths if p not in excluded]
        reg = [p for p in paths if is_registry_path(p) and registry_key_exists(p)]
        fs = [p for p in paths if not is_registry_path(p)]
        chain_dirs = _declared_chain_dirs(game_id)
        ok, count, _ = scan_relevant_save_mtimes(
            fs,
            registry_paths=reg,
            chain_dirs=chain_dirs,
            stop_if_newer_than=max_prev,
        )
        return ok and count == int(expected or 0)

    # ── Save-state derivation ────────────────────────────────────────────────
    # These two used to live inline in create_backup. They are shared now
    # because the regression check has to reproduce EXACTLY the same view of
    # a game's saves — same file filtering, same archive names, same
    # fingerprints — or the state hash it computes would not be comparable
    # with the save_hash recorded on the backups it compares against. Two
    # copies of this would drift on the first change to either, and the
    # comparison would start lying rather than failing loudly.

    @staticmethod
    def _collect_save_files(valid_paths: list, chain_dirs, recent_file_set=None,
                            excluded_files: dict | None = None):
        """Candidate save files as ``(file, relative_root)`` pairs.

        *recent_file_set*, when given, restricts the result to files that were
        modified recently (selective backups).

        *excluded_files* maps a save path to the file names under it the user
        unticked — ``{save path: {relative name}}``, both casefolded.
        """
        all_files: list[tuple[Path, Path]] = []
        excluded_files = excluded_files or {}
        for sp in valid_paths:
            skip_rel = excluded_files.get(str(sp).casefold()) or set()
            if sp.is_dir():
                for f in sp.rglob("*"):
                    if not f.is_file():
                        continue
                    if _is_skip_file(f):
                        continue
                    if _is_in_skipped_subdir(f, sp, chain_dirs):
                        continue
                    if skip_rel:
                        try:
                            if str(f.relative_to(sp)).replace(
                                    "\\", "/").casefold() in skip_rel:
                                continue
                        except ValueError:
                            pass
                    if recent_file_set is not None:
                        try:
                            if str(f.resolve()) not in recent_file_set:
                                continue
                        except OSError:
                            continue
                    try:
                        all_files.append((f, sp.parent))
                    except OSError:
                        pass
            elif sp.is_file():
                if is_never_restored(sp.name):
                    # A file picked as the save itself is taken as it is,
                    # whatever its type - but not a program: no restore would
                    # ever put it back (core.zip_guard).
                    logger.warning(f"Not backing up {sp.name}: a program file, not a save")  # i18n-ignore (log text)
                    continue
                if recent_file_set is not None:
                    try:
                        if str(sp.resolve()) in recent_file_set:
                            all_files.append((sp, sp.parent))
                    except OSError:
                        pass
                else:
                    all_files.append((sp, sp.parent))
        return all_files

    def _build_manifest(self, all_files, valid_reg, prev_manifest: dict):
        """Fingerprint every file and registry key, and hash the whole state.

        Returns ``(manifest, resolved_files, reg_exports, changed, state_hash)``.

        Each file's fingerprint is ``size|mtime|sha256``; a file counts as
        changed only when its CONTENT hash differs from *prev_manifest*'s — a
        rewrite with identical bytes but a fresh mtime is not a change (that
        mtime-only false positive is what produced redundant backups).
        Unchanged files are never re-read: _file_fingerprint reuses the stored
        content hash while size and mtime still match, which is what makes
        this cheap enough to run outside of taking a backup.
        """
        import hashlib
        manifest: dict[str, str] = {}     # arc_name → "size|mtime|sha256"
        resolved_files: list[tuple[Path, Path, str]] = []  # (file, rel_root, arc_name)
        changed_arc_names: list[str] = []
        seen_arc_names: set[str] = set()

        for f, rel_root in all_files:
            try:
                arc_name = str(f.relative_to(rel_root))
                if arc_name in seen_arc_names:
                    prefix = f"_{hashlib.sha256(str(rel_root).encode()).hexdigest()[:8]}"
                    parts = Path(arc_name).parts
                    if len(parts) > 1:
                        arc_name = str(Path(parts[0] + prefix) / Path(*parts[1:]))
                    else:
                        p = Path(parts[0])
                        arc_name = f"{p.stem}{prefix}{p.suffix}"
                seen_arc_names.add(arc_name)

                fp = self._file_fingerprint(f, prev_manifest.get(arc_name, ""))
                manifest[arc_name] = fp
                resolved_files.append((f, rel_root, arc_name))

                if self._fp_content(fp) != self._fp_content(prev_manifest.get(arc_name, "")):
                    changed_arc_names.append(arc_name)
            except (OSError, ValueError) as e:
                logger.warning(f"Skipping file {f}: {e}")

        # ── Registry exports (state INSIDE registry values) ────────────────
        # Canonical JSON per key: identical registry state ⇒ identical bytes
        # ⇒ the same content-hash change detection files get.
        # Import here: create_backup imports the same helpers for path split,
        # but that local bind is not visible inside this method.
        from core.registry_saves import (
            export_registry_key, registry_arc_name, registry_export_fingerprint,
        )
        reg_exports: list[tuple[str, bytes]] = []   # (arc_name, data)
        for rp in valid_reg:
            data = export_registry_key(rp)
            if data is None:
                logger.warning(f"Registry export failed, key skipped: {rp}")
                continue
            arc_name = registry_arc_name(rp)
            if arc_name in seen_arc_names:
                continue        # two keys sanitizing identically — keep first
            seen_arc_names.add(arc_name)
            fp = registry_export_fingerprint(data)
            manifest[arc_name] = fp
            reg_exports.append((arc_name, data))
            if self._fp_content(fp) != self._fp_content(prev_manifest.get(arc_name, "")):
                changed_arc_names.append(arc_name)

        # Files that were DELETED since the previous backup
        deleted_files = set(prev_manifest.keys()) - set(manifest.keys())
        if deleted_files:
            changed_arc_names.extend(f"[deleted] {d}" for d in deleted_files)

        return (manifest, resolved_files, reg_exports, changed_arc_names,
                self.state_hash_of(manifest))

    def state_hash_of(self, manifest: dict) -> str:
        """The whole-state content hash for a manifest.

        Derived from the per-file content hashes, so it needs no extra read
        pass. This is what create_backup stores as ``save_hash`` and what the
        regression check compares against — one definition, both callers.
        """
        import hashlib
        h = hashlib.sha256()
        for arc in sorted(manifest):
            if is_never_restored(arc):
                # A program an older backup took and no backup takes now (see
                # NEVER_RESTORED_EXTENSIONS): with it counted, the saves would
                # never match that backup again and the game would read as
                # changed outside SaveSync. A manifest without one hashes as
                # it always did.
                continue
            h.update(f"{arc}|{self._fp_content(manifest[arc])}\n".encode())
        return h.hexdigest()

    @staticmethod
    def _fp_content(fp: str) -> str:
        """Content-hash component of a ``size|mtime|sha256`` fingerprint. Empty
        for a legacy ``size|mtime`` fingerprint (or a missing/unreadable file),
        so it compares as changed exactly once after an upgrade."""
        if not fp:
            return ""
        parts = fp.split("|")
        return parts[2] if len(parts) == 3 else ""

    @staticmethod
    def _content_hash(data: bytes) -> str:
        """SHA-256 of raw bytes — used for restore-time comparison."""
        import hashlib
        return hashlib.sha256(data).hexdigest()

    def _get_recent_files(self, save_paths: list[str], hours: int = 24,
                          keep_dirs: frozenset = frozenset()) -> list[Path]:
        """Get files modified in the last N hours for selective backup."""
        import time
        cutoff_time = time.time() - (hours * 3600)
        recent_files: list[Path] = []
        
        for spath in save_paths:
            p = Path(spath)
            if not p.exists():
                continue
                
            if p.is_file():
                try:
                    if p.stat().st_mtime >= cutoff_time:
                        recent_files.append(p)
                except OSError:
                    pass
            elif p.is_dir():
                try:
                    for f in p.rglob("*"):
                        if f.is_file():
                            if _is_skip_file(f):
                                continue
                            if _is_in_skipped_subdir(f, p, keep_dirs):
                                continue
                            try:
                                if f.stat().st_mtime >= cutoff_time:
                                    recent_files.append(f)
                            except OSError:
                                pass
                except OSError:
                    pass
                    
        return recent_files

    def create_backup(
        self,
        game_id: str,
        game_name: str,
        save_paths: list[str],
        exe_path: str = "",
        note: str = "",
        max_size_mb: int = 512,
        computed_folder_name: str | None = None,
        force: bool = False,
        selective: bool = False,
        recent_hours: int = 24,
        origin: str = "local",
        name_history: list[str] | None = None,
        excluded_paths: list[str] | None = None,
        pre_confirmation: bool = False,
        identity_alternates: list | None = None,
        return_status: bool = False,
        skip_mtime_preflight: bool = False,
        content_chains_override: list[str] | None = None,
        save_chains_override: list[str] | None = None,
        orphan: bool = False,
        recorded_save_paths: list[str] | None = None,
        orphan_dest_map: dict | None = None,
        report_regression: bool = False,
        check_unbacked: bool = False,
        extra_metadata: dict | None = None,
        config_changed: bool = False,
        bypass_debounce: bool = False,
    ) -> ("Optional[BackupEntry] | tuple[Optional[BackupEntry], bool] "
          "| tuple[Optional[BackupEntry], bool, Optional[BackupEntry] | str]"):
        """Create a zip backup of all save paths for a game.
        Skips silently if nothing changed since last backup (unless force=True).

        Args:
            selective: If True, only backup files modified in recent_hours
            recent_hours: Hours to look back for modified files when selective=True
            name_history: Past names of this game; used to migrate old backup
                folders into the current computed_folder_name folder.
            excluded_paths: Entries from *save_paths* the user deselected during
                a save confirmation (GameEntry.excluded_save_paths). They stay
                in the game's normal path list (still shown, still editable,
                still re-includable) but are skipped here — never zipped,
                never counted toward the change-hash, never selected by
                selective/recent-files mode — so a deselection actually means
                something instead of being silently ignored at backup time.
            pre_confirmation: Mark this backup as TEMPORARY — created from
                auto-detected save paths the user has not confirmed yet
                (first session of a game auto-added from the overlay). Such
                backups protect the player's saves during that first session
                and are restorable in-game, but they are excluded from cloud
                upload until the paths are confirmed. On confirmation they
                are promoted to definitive (promote_pre_confirmation_backups)
                or discarded (discard_pre_confirmation_backups) when the
                detections are rejected/suppressed. Same store and same
                rotation limits as ordinary backups.
            identity_alternates: Set (with pre_confirmation also True) when
                the reason this backup is temporary isn't an unconfirmed
                PATH but an unconfirmed IDENTITY — a name-similarity match
                that could be one of several library entries (see
                main_window's _identity_still_ambiguous). [(game_id, name),
                …] candidates, stored on the backup itself so the question
                survives an app restart even after the live overlay's own
                in-memory state is gone. Marks the backup identity_pending,
                which every promote/discard/resolve helper below excludes
                by default — landing on the wrong entry's rotation limit
                before the mystery is answered could silently evict that
                entry's own real older backups to make room, which is
                worse than leaving a handful of zips temporary a while
                longer. Only main_window's actual identity-resolution
                call sites (_apply_path_add_version, _apply_path_overwrite,
                and adopt_backups' own only_identity_pending) ever touch
                these on purpose.
            skip_mtime_preflight: When True, skip the light mtime/count check
                (caller already ran ``is_backup_current`` / an equivalent scan).
            content_chains_override / save_chains_override: When set, used
                instead of deriving chains from the library (hand-added
                orphan archives have no GameEntry yet).
            orphan: Index like any other backup, but not tied to a library
                game — proposed later via the same cloud-saves notification.
            recorded_save_paths: When set, stored on the index instead of the
                zip source paths (collection archives: zip from the copy,
                record the destination / zip-root label).
            orphan_dest_map: ``{source path: {"path", "chain", "content"}}`` —
                the restore destination each SOURCE folder rebuilds to, kept
                per source rather than by list position. save_paths on an
                orphan entry is positional against the sources that were
                READABLE when it was taken, so an unplugged drive used to
                shift every destination one slot to the left and hand the
                next backup somebody else's chain. Keyed by the source, it
                cannot drift. Merged with what the archive already knows.
            report_regression: When True, ``return_status`` is implied and
                the return becomes a 3-tuple ``(entry, created, flag)`` where
                *flag* is one of: ``None`` (nothing wrong), a ``BackupEntry``
                (state exactly matches that OLDER backup — a regression),
                or the string ``"unbacked"`` (state matches no known backup
                at all — new, untracked content). A state that exactly
                matches an OLDER backup instead of the newest is never
                written as a new backup regardless of this flag — that
                protection is unconditional, every caller gets it, this only
                controls whether the caller is TOLD which older backup it
                matched (for a review panel) or the held-back entry just
                comes back silently the same shape "already current" always
                has.
            bypass_debounce: The backup after the game EXITED. The 30 s
                debounce exists to stop autosave churn from writing a backup
                per save; it must not apply here, where holding the backup off
                leaves the end of the session unbacked (the next launch then
                reports it as an unbacked change) — e.g. an in-game timer
                backup moments before closing, or a manual one. Content
                identical to the newest backup is still skipped.
            extra_metadata: Merged into the entry's cloud_metadata BEFORE it is
                indexed — so a marker that decides which line of history the
                row belongs to (see MANUAL_VERSION_KEY) is already there when
                the limits are enforced, and cannot push a real backup out
                to make room for a row that is not part of that line.
            check_unbacked: The "unbacked" hold-back (content matches no
                backup in this game's history at all, not the newest, not
                any older one) only happens when this is True, separately
                from report_regression, because unlike a regression this IS
                what ordinary new play looks like. It's only a risk worth
                pausing for when nothing tracked that play happening at all
                (a manual "Backup Now" click, Backup Tutti) — the in-game
                timer and the exit backup are themselves the thing that
                would have tracked it, so they always leave this False and
                write genuinely new content straight through, same as ever.
                force=True is the deliberate bypass (skips every dedup gate,
                every one of these included): a reviewer's own "keep it
                anyway" action re-calls this with force=True.
            config_changed: What the backup is MADE OF just changed — a save
                path added or dropped, a file unticked, another install
                selected — and this is the backup of the new configuration.
                The gates that read a difference from the history as a
                warning sign are off for it: that history was taken with a
                different set of folders, so "matches an older backup" is
                what dropping a path normally looks like, not a regression,
                and "matches nothing" is the new set meeting a history that
                never saw it. The 30 s debounce and the mtime preflight (blind
                to the exclusion lists) are off too. What stays is "identical
                to the newest backup — nothing to write", which is why this is
                not force=True: nothing changed, nothing is written twice.
        """
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        if config_changed:
            skip_mtime_preflight = True
        # A held-back "unbacked" result is meaningless to a caller that
        # can't see the 3rd tuple slot — it would look like a plain dedup
        # skip, with no way to ever learn why nothing got written.
        report_regression = report_regression or check_unbacked

        def _ret(_entry, _created, _regressed_to=None):
            # created=True only for a genuinely new backup; callers gate sync /
            # notifications / last_backed_up on it instead of guessing from a
            # timestamp window.
            if report_regression:
                return (_entry, _created, _regressed_to)
            return (_entry, _created) if return_status else _entry

        excluded_set = set(excluded_paths or [])
        if excluded_set:
            skipped = [p for p in save_paths if p in excluded_set]
            if skipped:
                logger.debug(f"create_backup: skipping {len(skipped)} excluded path(s) for '{game_name}': {skipped}")
            save_paths = [p for p in save_paths if p not in excluded_set]

        # Virtual registry entries (Unity PlayerPrefs & co.) ride along in
        # save_paths; they are exported to JSON inside the zip instead of
        # being walked as folders.
        from core.registry_saves import (is_registry_path, registry_key_exists,
                                         export_registry_key, registry_arc_name,
                                         registry_export_fingerprint,
                                         registry_last_write)
        reg_save_paths = [p for p in save_paths if is_registry_path(p)]
        fs_save_paths = [p for p in save_paths if not is_registry_path(p)]
        valid_reg = [r for r in reg_save_paths if registry_key_exists(r)]
        # Directories the user's own recorded chain passes through are never
        # treated as game assets — see _is_in_skipped_subdir.
        chain_dirs = _declared_chain_dirs(game_id)
        valid_paths = [Path(p) for p in fs_save_paths if Path(p).exists()]
        if not valid_paths and not valid_reg:
            logger.warning(f"No valid save paths for backup of '{game_name}'")
            return _ret(None, False)

        # Resolve current folder name
        game_folder = get_install_folder_name(exe_path, game_name, game_id, computed_folder_name)

        # ── Folder migration: move old-name directories into current folder ──
        if name_history:
            self._migrate_old_backup_folders(
                game_id, game_folder, name_history, exe_path
            )
        # Index-driven migration: Backup All (and other callers that never
        # pass name_history) must still consolidate a game whose
        # computed_folder_name changed without recording the old folder in
        # name_history. The actual index is the source of truth for where a
        # game's backups live, so move any of them that aren't in the
        # current folder yet. Safe when there's nothing to do.
        self._migrate_stale_backup_folders(game_id, game_folder)

        # NOT created yet. Every early return below this point — the mtime
        # preflight, "no files found", the unchanged-hash gate, the 30s
        # debounce, the size limit — used to leave an empty directory
        # standing, and _unique_backup_folder counts any directory as a name
        # already taken. So the next attempt at the same title landed on
        # "<title>_2", left another empty one, and the run after that on
        # "<title>~<tag>": four folders, no zips, no index, one archive. The
        # folder is minted where the zip is written and nowhere else.
        game_backup_dir = BACKUP_DIR / game_folder

        backup_id = f"{game_id}_{now.strftime('%Y%m%d_%H%M%S')}"
        # A backup id is only precise to the second, and two backups of one
        # game CAN land inside the same one: force=True skips the 30s
        # debounce that otherwise keeps them apart (a pre-restore safety
        # copy, an archive minted by hand). When that happened the second
        # zip overwrote the first at the same path and the index gained a
        # second row pointing at it — one backup on disk, two in the list,
        # and whichever the user picked restored the same bytes. Take the
        # next free id instead.
        _taken = {b.backup_id for b in self.get_backups_for_game(game_id)}
        if backup_id in _taken or (game_backup_dir / f"{backup_id}.zip").exists():
            _stem = backup_id
            for _n in range(2, 100):
                backup_id = f"{_stem}_{_n}"
                if (backup_id not in _taken
                        and not (game_backup_dir / f"{backup_id}.zip").exists()):
                    break
        zip_path = game_backup_dir / f"{backup_id}.zip"
        # Build set of recently modified files for selective mode
        recent_file_set: set[str] | None = None
        if selective:
            import time as _time
            recent_files = self._get_recent_files(fs_save_paths, recent_hours, chain_dirs)
            reg_recent = any(
                registry_last_write(r) >= _time.time() - recent_hours * 3600
                for r in valid_reg)
            if not recent_files and not reg_recent:
                logger.info(f"Selective backup skipped for '{game_name}' — no recent changes")
                return _ret(None, False)
            recent_file_set = {str(f.resolve()) for f in recent_files}

        # ── Mtime/date preflight (before collect + manifest) ───────────────
        # When every save mtime is still ≤ the newest mtime recorded on the
        # previous backup and the entry count matches, skip without walking
        # into hashing. Newer mtimes fall through to the content path.
        # The game's own history first, newest first — then any versions added
        # by hand. Those are dated when they were ADDED, so by date one of them
        # is the "newest", and the mtime preflight, the manifest and the hash
        # below would all be the live saves measured against saves that may be
        # older than they are, with the same number of files: "already
        # current". They stay in the list — a state the saves may match — but
        # never at its head.
        recent = self._history_for_comparison(game_id) if not force else []
        prev_manifest: dict = {}
        if recent and not selective:
            prev_meta = recent[0].cloud_metadata or {}
            prev_manifest = prev_meta.get("file_manifest") or {}
            if prev_manifest and not skip_mtime_preflight:
                max_prev = prev_meta.get("saves_max_mtime")
                try:
                    max_prev = float(max_prev) if max_prev is not None else 0.0
                except (TypeError, ValueError):
                    max_prev = 0.0
                if max_prev <= 0:
                    max_prev = self._manifest_max_mtime(prev_manifest)
                expected = prev_meta.get("saves_entry_count")
                if expected is None:
                    expected = len(prev_manifest)
                if max_prev > 0 and self._saves_unchanged_by_mtime(
                        valid_paths, valid_reg, chain_dirs,
                        max_prev, int(expected or 0)):
                    logger.info(
                        f"Backup already current for '{game_name}' — mtime preflight"
                    )
                    return _ret(recent[0], False)

        # Files the user unticked, for any game. Unticking one is the answer
        # to "should this be backed up", so a backup that took it anyway was
        # answering a different question — the tick used to steer only what
        # a later scan proposed. The file stays LISTED either way: unticking
        # is "not this", not "forget this", and the box is there to be
        # ticked again.
        all_files = self._collect_save_files(
            valid_paths, chain_dirs, recent_file_set,
            self._excluded_files_for(game_id))

        if not all_files and not valid_reg:
            logger.warning(f"No files found to backup for '{game_name}'")
            return _ret(None, False)

        # ── Per-file change detection (content-based) ──────────────────────
        # Each file's fingerprint is size|mtime|sha256; a file counts as
        # "changed" only when its CONTENT hash differs from the previous
        # backup's — a rewrite with identical bytes but a fresh mtime is NOT a
        # change (that mtime-only false positive is what produced redundant
        # backups). The zip ALWAYS contains ALL files (every backup is
        # self-contained), but we skip creating a new one if nothing changed.
        # Unchanged files are never re-read: _file_fingerprint reuses the
        # stored content hash when size+mtime still match.
        if not prev_manifest and recent:
            prev_manifest = (recent[0].cloud_metadata or {}).get("file_manifest", {}) or {}
        (new_manifest, resolved_files, reg_exports,
         changed_arc_names, current_hash) = self._build_manifest(
            all_files, valid_reg, prev_manifest)

        # Dedup gates (skipped entirely when force=True → recent is empty):
        if recent:
            last_hash = (recent[0].cloud_metadata or {}).get("save_hash", "")
            if current_hash and current_hash == last_hash:
                logger.info(f"Backup already current for '{game_name}' — reusing existing")
                return _ret(recent[0], False)
            # A state SaveSync itself put there is an intended one, not a
            # regression. The gate below reads "matches an OLDER backup" as
            # "something put an earlier state back", and a restore does exactly
            # that on purpose — so the next Backup Now / Backup Tutti held the
            # game back against the restore the person had just asked for, and
            # asking again ("Restore the newest") only moved which backup it
            # matched. detect_regression has always honoured the marker a
            # restore leaves (get_last_restored_backup_id); this gate did not.
            #
            # Likewise the newest row of the MAIN history stands for "now" even
            # when a side copy (see is_side_backup) is newer by timestamp: a
            # pre-restore copy is the newest row right after a restore, and the
            # current state matching the real newest is the opposite of a
            # regression.
            _intended = []
            _restored_id = self.get_last_restored_backup_id(game_id)
            if _restored_id:
                _intended += [b for b in recent if b.backup_id == _restored_id]
            _main_line = [b for b in recent if not self.is_side_backup(b)]
            if _main_line and _main_line[0] is not recent[0]:
                _intended.append(_main_line[0])
            for _cand in _intended:
                _cm = (_cand.cloud_metadata or {}).get("file_manifest") or {}
                if self._manifest_is_comparable(_cm) and current_hash == self.state_hash_of(_cm):
                    logger.info(
                        f"Backup already current for '{game_name}' — the state is "
                        f"backup {_cand.backup_id} (restored / newest of the main history)")
                    return _ret(_cand, False)
            # current_hash differs from the newest backup — genuinely
            # different content, which is exactly the condition under which
            # a backup normally gets written below. Before doing that:
            # playing a game produces content that has never existed
            # before, so landing exactly on an OLDER backup's state instead
            # of the newest cannot be the result of play — something put an
            # earlier state back (a launcher's cloud sync, a manual copy,
            # an external tool) and writing a new backup here would absorb
            # that regressed state as if it were normal progress, silently
            # losing the one signal that anything was ever wrong. Caught
            # HERE, unconditionally, for every caller (single backup, Backup
            # Tutti, the in-game timer — they all funnel through this one
            # function) using the hash already computed above for the dedup
            # gate, not a second pass over the files. force=True is the
            # deliberate bypass (recent is then empty, so this never runs):
            # a reviewer's own "keep it anyway" action re-calls with it set.
            for _older in (recent[1:] if not config_changed else ()):
                _older_manifest = (_older.cloud_metadata or {}).get("file_manifest") or {}
                if not self._manifest_is_comparable(_older_manifest):
                    continue
                if current_hash != self.state_hash_of(_older_manifest):
                    continue
                logger.warning(
                    f"Backup held back for '{game_name}': current state matches "
                    f"an older backup ({_older.backup_id}, {_older.created_at}) "
                    f"instead of the newest — looks like a regression, not new play")
                return _ret(_older, False, _older)
            # Content that matches nothing in this game's backup history at
            # all — not the newest, not any older one either — is exactly
            # what legitimate new play produces, so writing it through is
            # the right default... EXCEPT when the caller opts in
            # (check_unbacked=True — the "outside the game" manual/Backup
            # Tutti path). There, nothing tracked this content happening:
            # it's most likely an ordinary offline play session, but it
            # could just as well be a change SaveSync never saw happen at
            # all — exactly the gap a launch-time check can't cover for a
            # game that's never launched through SaveSync. Hold it back and
            # let the reviewer confirm instead of absorbing it silently.
            # Unlike the regression gate above this is opt-in, not
            # unconditional: the in-game timer and exit backup leave
            # check_unbacked False and always write genuinely new content
            # straight through — required for normal play to ever get
            # backed up in the first place. "unbacked" here is a sentinel,
            # not a BackupEntry — there is no matched entry to point at,
            # unlike the regression case above.
            if check_unbacked and not config_changed:
                logger.warning(
                    f"Backup held back for '{game_name}': current state matches "
                    f"no known backup — unrecognized/untracked change")
                return _ret(recent[0], False, "unbacked")
            # Hard debounce: never more than 1 backup per 30 seconds. Against
            # the main history's newest for an ordinary backup: a pre-restore
            # copy taken moments ago is a side copy, and must not hold a real
            # backup of new play off for half a minute.
            _deb = (_main_line[0] if (_main_line and not pre_confirmation)
                    else recent[0])
            try:
                age = (now - _deb.created_dt).total_seconds()
            except (ValueError, TypeError):
                age = 999  # malformed timestamp, allow backup
            if age < 30 and not config_changed and not bypass_debounce:
                # Not for a change of WHICH folders are saved: a path confirmed
                # or dropped seconds after the exit backup is not autosave
                # churn, and holding it off — silently, the caller then logs
                # "completed" for the old entry it was handed back — left the
                # new path with no backup at all until the next launch measured
                # it against a history that had never seen it.
                if not self._save_roots_changed(new_manifest, _deb):
                    logger.info(
                        f"Backup skipped for '{game_name}' — the last one is "
                        f"{age:.0f}s old (30s debounce)")
                    return _ret(_deb, False)
                logger.info(
                    f"Backup for '{game_name}' goes ahead inside the 30s "
                    f"debounce: the folders being saved changed")

        if not changed_arc_names:
            logger.info(f"Backup skipped for '{game_name}' — all {len(new_manifest)} files unchanged (per-file check)")
            return _ret(recent[0] if recent else None, False)

        # Pre-scan total size (ALL files — zip is always self-contained)
        max_bytes = max_size_mb * 1024 * 1024
        total_bytes = sum(len(d) for _, d in reg_exports)
        for f, _, _ in resolved_files:
            try:
                total_bytes += f.stat().st_size
            except OSError:
                pass

        if total_bytes > max_bytes:
            logger.error(
                f"Backup aborted for '{game_name}': "
                f"{total_bytes // (1024*1024)} MB exceeds limit of {max_size_mb} MB"
            )
            return _ret(None, False)

        zip_path_tmp = None
        try:
            # Write ALL files to .tmp first, then atomic rename.
            # Every backup is a complete snapshot so any single backup can
            # be restored without depending on previous ones.
            game_backup_dir.mkdir(parents=True, exist_ok=True)
            zip_path_tmp = zip_path.with_suffix(".tmp")
            failed_arc_names: set[str] = set()
            with zipfile.ZipFile(zip_path_tmp, "w", zipfile.ZIP_DEFLATED) as zf:
                for f, rel_root, arc_name in resolved_files:
                    try:
                        zf.write(f, arc_name)
                    except (OSError, ValueError) as e:
                        logger.warning(f"Skipping file {f}: {e}")
                        failed_arc_names.add(arc_name)
                for arc_name, data in reg_exports:
                    zf.writestr(arc_name, data)

            if failed_arc_names:
                # A file that failed to write isn't actually in the zip, so it
                # can't be left in the manifest with a valid-looking fingerprint —
                # the fingerprint fast path would then reuse that stale hash and
                # the file would stay silently missing from every future backup.
                for _arc in failed_arc_names:
                    new_manifest.pop(_arc, None)
                changed_arc_names = [c for c in changed_arc_names if c not in failed_arc_names]
                # current_hash is the WHOLE-STATE hash _build_manifest computed
                # before this write even started, so it still reflects the
                # failed file as present — storing it as this backup's
                # save_hash would let the dedup gate above match it again next
                # run (same files, same would-be hash) and skip re-zipping the
                # file forever. Blanking it means that gate can never fire on
                # this entry; the per-file fingerprint path (now missing this
                # arc_name from the manifest) is what actually retries it.
                current_hash = ""

            zip_path_tmp.replace(zip_path)

            changed_real = [c for c in changed_arc_names if not c.startswith("[deleted]")]
            n_deleted = len(changed_arc_names) - len(changed_real)
            logger.info(
                f"Backup: {len(changed_real)}/{len(new_manifest)} files changed, "
                f"{n_deleted} deleted since previous backup"
            )

            metadata = {
                "save_hash": current_hash,
                "file_manifest": new_manifest,
                "files_changed": len(changed_real),
                "files_total": len(new_manifest),
                "backup_type": "full",  # always self-contained
                "saves_max_mtime": self._manifest_max_mtime(new_manifest),
                "saves_entry_count": len(new_manifest),
            }
            if pre_confirmation:
                metadata["pre_confirmation"] = True
            if extra_metadata:
                metadata.update(extra_metadata)
            if identity_alternates:
                metadata["identity_pending"] = True
                metadata["identity_alternates"] = [
                    {"id": gid, "name": name} for gid, name in identity_alternates if gid
                ]
            if orphan:
                metadata["orphan"] = True
                # The folders the zip was actually READ from. save_paths on an
                # orphan entry holds the destination/zip-root label instead, so
                # without this nothing remembers where the archive came from —
                # which is what a scheduled re-backup needs, and what lets the
                # restore picker open at the source instead of the drive root.
                #
                # MERGED with what the archive already recorded, never
                # replacing it. This backup read the folders that were here;
                # an archive also knows about ones that are not — an external
                # drive off its cable, a folder the user switched off — and
                # writing only what was read would forget them permanently,
                # one scheduled run after the drive was unplugged.
                _prev = recent[0] if recent else None
                _known = self.orphan_source_paths(_prev) if _prev else []
                _seen = {p.casefold() for p in _known}
                _sources = list(_known)
                for _p in (str(x) for x in valid_paths):
                    if _p.casefold() not in _seen:
                        _seen.add(_p.casefold())
                        _sources.append(_p)
                metadata["orphan_source_paths"] = _sources
                _skipped = self.orphan_sources_skipped(_prev) if _prev else []
                if _skipped:
                    metadata[self.ORPHAN_SKIPPED_KEY] = _skipped
                # Where each SOURCE rebuilds to, kept against the source
                # rather than by list position — see the parameter's note.
                # Three shapes, and telling them apart is the whole point:
                # a profile chain resolves to an absolute path on this
                # machine, an install-relative chain ("www/save") cannot be
                # resolved until there is a game to anchor it, and a live
                # folder IS its own destination. None of the three is the
                # archive's stripped title, which names the backup FOLDER
                # and nothing else.
                _dmap = dict(self.orphan_dest_map(_prev) if _prev else {})
                for _src, _rec in (orphan_dest_map or {}).items():
                    if _src and isinstance(_rec, dict):
                        _dmap[str(_src).casefold()] = {
                            "path": str(_rec.get("path") or ""),
                            "chain": str(_rec.get("chain") or ""),
                            "content": str(_rec.get("content") or ""),
                        }
                if _dmap:
                    metadata[self.ORPHAN_DEST_KEY] = _dmap

            _recorded_paths = [str(p) for p in valid_paths] + valid_reg
            if recorded_save_paths is not None:
                # Zip still used valid_paths; index carries destinations /
                # zip-root labels (parallel list, padded/truncated to match).
                _rec = [str(p) for p in recorded_save_paths if p]
                if _rec:
                    while len(_rec) < len(_recorded_paths):
                        _rec.append(_rec[-1])
                    _recorded_paths = _rec[:len(_recorded_paths)]
            if save_chains_override is not None:
                _save_chains = list(save_chains_override)
                while len(_save_chains) < len(_recorded_paths):
                    _save_chains.append("")
                _save_chains = _save_chains[:len(_recorded_paths)]
            else:
                _save_chains = self._install_relative_chains(
                    _recorded_paths, exe_path, game_id)
            if content_chains_override is not None:
                _content = list(content_chains_override)
                while len(_content) < len(_recorded_paths):
                    _content.append("")
                _content = _content[:len(_recorded_paths)]
            else:
                _content = _content_chains(_recorded_paths, game_id)
            entry = BackupEntry(
                game_id=game_id,
                game_name=game_name,
                backup_id=backup_id,
                created_at=now.isoformat(),
                machine_id=get_machine_id(),
                save_paths=_recorded_paths,
                zip_path=str(zip_path),
                size_bytes=zip_path.stat().st_size,
                note=note,
                cloud_metadata=metadata,
                origin=origin,
                exe_path=exe_path,
                save_chains=_save_chains,
                content_chains=_content,
                name_history=_names_for_row(
                    name_history, self._library_name_history(game_id), game_name),
            )
            with _index_lock:
                self._index.append(entry)
            # A backup nobody has looked at is not yet one anyone can rely on:
            # the dot stayed grey until a sweep happened to come round (up to a
            # schedule's worth of days later) — and a sweep that had already
            # listed its archives never saw this one at all. Checked here, on
            # the zip just written, and saved with the same index write.
            self._verify_on_arrival(backup_id)
            self._save_game_index(game_id)
            self._enforce_limits(game_id)
            if not pre_confirmation and not (extra_metadata or {}).get(self.MANUAL_VERSION_KEY):
                # Genuinely new, trusted progress past whatever was last
                # restored — see clear_last_restored's own docstring for
                # why the flag doesn't need to survive this. A version added
                # by hand is not progress: the game has not moved.
                self.clear_last_restored(game_id)
            self.backup_created.emit(entry)
            logger.info(f"Backup created: {backup_id} ({entry.size_human})")
            return _ret(entry, True)
        except Exception as e:
            # Cleanup on failure
            if zip_path_tmp is not None and zip_path_tmp.exists():
                try:
                    zip_path_tmp.unlink()
                except OSError:
                    pass
            logger.error(f"Backup failed for '{game_name}': {e}")
            return _ret(None, False)

    @staticmethod
    def _install_relative_chains(save_paths: list, exe_path: str,
                                 game_id: str = "") -> list:
        """Express each save path relative to the game's install folder.

        Two sources, in order: the executable being backed up (subtract its
        folder), and — when there is no executable — the destination the user
        registered by hand for this game, which is exactly this chain and is
        the only thing that survives the game not existing yet.

        "" for anything that isn't install-relative (a profile path), so the
        list stays positionally parallel to save_paths.
        """
        from core.registry_saves import is_registry_path
        install_dir = None
        if exe_path:
            try:
                install_dir = Path(exe_path).parent.resolve()
            except (OSError, ValueError):
                install_dir = None

        # Only consulted when there is no executable to subtract; per path,
        # since one game can have declared more than one destination.
        def declare(path: str) -> str:
            if install_dir is not None or not game_id:
                return ""
            return _declared_chain(game_id, path)

        chains = []
        for path in save_paths:
            if is_registry_path(path):
                chains.append("")
                continue
            if install_dir is not None:
                try:
                    chains.append(Path(path).resolve().relative_to(install_dir).as_posix())
                except (ValueError, OSError):
                    chains.append("")
                continue
            # No executable on file: fall back to what the user declared, but
            # only when the path really ends with it — otherwise it describes
            # some other save location of the same game.
            declared = declare(path)
            if declared and Path(path).as_posix().lower().endswith(
                    "/" + declared.strip("/").lower()):
                chains.append(declared.strip("/"))
            else:
                chains.append("")
        return chains

    def _resolve_cross_machine_paths(self, entry: "BackupEntry",
                                     lib_game_id: str = "") -> list[str]:
        """Cross-machine resolution with registry pass-through.

        Virtual ``registry:HKCU\\...`` entries are user-relative BY NATURE —
        there is nothing to rebase across machines — so they are carved out,
        the filesystem tiers run on the rest, and they are spliced back in.
        """
        from core.registry_saves import is_registry_path
        all_paths = list(entry.save_paths or [])
        reg = [p for p in all_paths if is_registry_path(p)]
        if not reg:
            return self._resolve_cross_machine_fs_paths(entry, lib_game_id)
        from dataclasses import replace as _dc_replace
        fs_entry = _dc_replace(entry, save_paths=[p for p in all_paths
                                                  if not is_registry_path(p)])
        resolved_fs = self._resolve_cross_machine_fs_paths(fs_entry, lib_game_id)
        # A tier may return the library entry's paths, which can already
        # contain the registry entries — dedupe before splicing back.
        return [p for p in resolved_fs if p not in reg] + reg

    def _resolve_cross_machine_fs_paths(self, entry: "BackupEntry",
                                        lib_game_id: str = "") -> list[str]:
        """Resolve a backup's recorded save_paths to valid locations on
        *this* machine, transparently handling backups restored on a
        different PC or under a different OS user account.

        *lib_game_id*: the LOCAL library game_id to resolve against. Defaults
        to the backup's own game_id, but callers restoring a cross-PC backup
        that is still filed under a foreign game_id pass the local id so the
        library entry (and its index save path) can still be found.

        Four tiers, cheapest/most-precise first — evaluated per path so a
        game with several save_paths can mix outcomes:

          1. Already valid here (same PC, or paths that don't depend on the
             user account) — left untouched. The overwhelming common case.
          2. Username substitution — most cross-PC mismatches are nothing
             more than a different account name in an otherwise identical
             profile path (...\\Users\\OLD\\AppData\\... →
             ...\\Users\\NEW\\AppData\\...). Cheap, deterministic, and keeps
             the exact folder structure recorded at backup time. Works
             identically for Windows Users\\, macOS /Users/, and Linux
             /home/ — it's a plain path-segment match, not tied to any
             specific subfolder convention like Roaming/AppData.
          3. Install-directory-relative rebasing — for a save path that
             lives INSIDE the game's own install folder rather than a
             per-user profile (e.g. <install_dir>/saves/slot1), the drive
             letter or parent path can differ completely between machines
             (D:\\Games\\MyGame vs E:\\SteamLibrary\\MyGame) while the
             portion *relative to the exe* stays identical. Recomputing
             that relative portion against the exe's CURRENT location on
             this machine resolves it exactly, without any scoring/
             guessing — this only requires knowing where the exe was at
             backup time (BackupEntry.exe_path) and where it is now
             (the library entry's own exe_path).
          4. Fresh detection — if any path still can't be resolved, re-run
             the same auto-detect engine the Add Game dialog uses (we
             already know the game's name / exe / appid from the library),
             which finds the right save folder(s) here even if the layout
             differs entirely (different store, fresh install that's never
             been run, or an exe_path we never actually recorded).

        Whichever tier resolves things, the corrected paths are written back
        into the library entry, so future restores — and the Add/Edit Game
        dialog — immediately reflect the correct, current-machine path
        instead of re-detecting (or showing nothing) every time.
        """
        paths = list(entry.save_paths or [])

        from core.library import get_library
        lib_entry = get_library().get_by_id(lib_game_id or entry.game_id)

        def _parent_exists(p: str) -> bool:
            # "Valid on this machine" = the path itself exists, or its
            # DIRECT parent does (a save leaf that just hasn't been created
            # yet under a real game folder). The previous grandparent check
            # (pp.parent.parent.exists()) accepted foreign paths from other
            # PCs whenever a generic ancestor happened to exist here — e.g.
            # old-PC "D:\Games\MyGame\save" was kept because "D:\Games"
            # exists locally, Tier 1 short-circuited the install-dir rebase
            # and re-detection, and the restore then fabricated the folder
            # on the wrong disk with an apparent success.
            # See _under_current_profile for the companion rule that covers
            # save folders not created yet at all (first save pending).
            try:
                pp = Path(p)
                return pp.exists() or pp.parent.exists()
            except (OSError, ValueError):
                return False

        def _under_current_profile(p: str) -> bool:
            """Accept a path under THIS user's standard save roots even when
            its parent chain does not exist yet: engines create their profile
            subfolders on the first save (e.g. Roaming/<Studio>/<Game>/save),
            the structure below the profile is machine-independent, and
            fabricating there is exactly where the game will write/read on
            this machine — the canonical case being a provider restore on a
            fresh system where the game has never saved locally.

            Deliberately restricted to the engine save roots (Roaming/
            Local/LocalLow/Documents/Saved Games, Temp excluded): foreign
            profiles, foreign disks, and arbitrary profile folders like
            Desktop still go through substitution/rebase/re-detection."""
            try:
                home = Path.home().resolve()
                rp = Path(p).resolve()
            except (OSError, ValueError):
                return False
            if _is_relative_to(rp, home / "AppData" / "Local" / "Temp"):
                return False   # never a save location
            for root in ("AppData/Roaming", "AppData/Local", "AppData/LocalLow",
                         "Documents", "Saved Games"):
                if _is_relative_to(rp, home.joinpath(*root.split("/"))):
                    return True
            return False

        def _rebase_on_current_install(p: str) -> Optional[str]:
            """Tier 3: if *p* sits under the OLD exe's install directory (or matches a game root),
            re-root the same relative path under the CURRENT exe's install directory."""
            old_exe = entry.exe_path
            new_exe = lib_entry.exe_path if lib_entry else ""
            if not old_exe or not new_exe:
                return None
            try:
                old_exe_p = Path(old_exe).resolve()
                new_exe_p = Path(new_exe).resolve()
                p_path = Path(p).resolve()
                old_parents = [old_exe_p.parent] + list(old_exe_p.parents)
                new_parents = [new_exe_p.parent] + list(new_exe_p.parents)
                for i, old_parent in enumerate(old_parents):
                    if i >= len(new_parents):
                        break
                    new_parent = new_parents[i]
                    if len(old_parent.parts) <= 1 or len(new_parent.parts) <= 1:
                        break
                    try:
                        if p_path == old_parent or old_parent in p_path.parents:
                            rel = p_path.relative_to(old_parent)
                            candidate = str(new_parent / rel)
                            return candidate
                    except Exception:
                        continue
            except (ValueError, OSError):
                return None
            return None

        def _under_current_install(p: str) -> bool:
            """Accept a save path under THIS machine's current install
            directory for the game even when it doesn't exist yet.

            The disk-location companion to _under_current_profile: a game that
            keeps its saves inside its own install folder (e.g. RPG Maker XP
            writing Save1.rxdata beside Game.exe) creates them on the first
            save, so the folder may legitimately not exist at restore time —
            and, unlike a foreign USER profile, fabricating a folder under the
            real, current install directory is exactly right. The install root
            (drive/path) is the other thing that changes between machines."""
            new_exe = lib_entry.exe_path if lib_entry else ""
            if not new_exe:
                return False
            try:
                install_dir = Path(new_exe).parent.resolve()
                rp = Path(p).resolve()
            except (OSError, ValueError):
                return False
            return _is_relative_to(rp, install_dir)

        def _rebase_on_declared_chain(p: str) -> Optional[str]:
            """Last install-relative resort: the chain RECORDED on the backup.

            Tier 3 subtracts the old executable from the old path, so it needs
            that executable. A backup taken while the game had none — a save
            folder registered by hand before the game itself existed — has
            nothing to subtract, yet its destination ("www/save under the
            game") was known all along and travels with the backup. With this
            machine's install folder that is all it takes.
            """
            chain = entry.chain_for(p) if hasattr(entry, "chain_for") else ""
            if not chain and lib_entry and hasattr(lib_entry, "chain_for_path"):
                chain = lib_entry.chain_for_path(p)
            new_exe = lib_entry.exe_path if lib_entry else ""
            if not chain or not new_exe:
                return None
            try:
                candidate = Path(new_exe).parent.joinpath(*chain.split("/"))
            except (OSError, ValueError):
                return None
            candidate_str = str(candidate)
            if candidate_str == p:
                return None
            return candidate_str if (_parent_exists(candidate_str)
                                     or _under_current_install(candidate_str)) else None

        def _resolve_via_tiers(paths_in: list[str]):
            """Run Tiers 1-3 over *paths_in* and return
            (resolved, all_ok, any_changed). The game's own recorded path is
            authoritative; only the two things that differ between machines or game versions are
            adjusted, and a not-yet-created target is accepted (restore creates
            it — the game would otherwise create it on first save):
              1. profile paths remain in this user's profile,
              2. install-relative paths rebase onto the current active executable version,
              3. username substitution across every users/home marker.
            """
            current_user = Path.home().name
            resolved_: list[str] = []
            all_ok_ = True
            any_changed_ = False
            for p in paths_in:
                # 1. Profile paths (e.g. AppData/Documents) always stay in profile
                if _under_current_profile(p):
                    resolved_.append(p)
                    continue

                # 2. Check if p was inside an older executable's install dir and rebase onto current active executable:
                rebased = _rebase_on_current_install(p)
                if rebased and rebased != p:
                    resolved_.append(rebased)
                    any_changed_ = True
                    continue

                # 3. Check declared relative chain on backup or library entry:
                declared = _rebase_on_declared_chain(p)
                if declared and declared != p:
                    resolved_.append(declared)
                    any_changed_ = True
                    continue

                # 4. Already under current active install directory or valid here:
                if _under_current_install(p) or _parent_exists(p):
                    resolved_.append(p)
                    continue

                # 5. Username substitution:
                substituted = next(
                    (c for c in _substitute_profile_user_candidates(p, current_user)
                     if _parent_exists(c) or _under_current_profile(c)),
                    None,
                )
                if substituted:
                    resolved_.append(substituted)
                    any_changed_ = True
                    continue

                resolved_.append(p)
                all_ok_ = False
            return resolved_, all_ok_, any_changed_

        if not paths:
            # Nothing recorded on the backup itself (can happen for some cloud
            # metadata round-trips) — skip straight to the library-index /
            # detection tiers below rather than giving up.
            all_ok = False
            resolved = []
        else:
            # ── Tiers 1+2+3 on the backup's own recorded save_paths ─────────
            resolved, all_ok, any_changed = _resolve_via_tiers(paths)
            if all_ok:
                if any_changed:
                    logger.info(
                        f"restore_backup: remapped save_paths to current machine "
                        f"for '{entry.game_name}': {resolved}"
                    )
                # Record on the library entry so future exit-backups cover the
                # restored location: fills "my saves" when empty, and when the
                # user already keeps their own path(s) the restored one is
                # APPENDED as an additional path — never dropped, never
                # clobbering what the user configured.
                self._persist_resolved_paths(resolved, lib_entry, merge=True)
                return resolved

        # ── Tier 3.5 — reconstruct from the LIBRARY INDEX path ─────────────
        # Before name-based detection: the library's stored save path (run
        # through the same user/disk tiers) is where the game actually
        # reads/writes here, while Tier 4's name matching rarely fits engine
        # 'productName' folders. Detection stays a genuine last resort.
        if lib_entry and lib_entry.save_paths:
            lib_resolved, lib_ok, lib_changed = _resolve_via_tiers(list(lib_entry.save_paths))
            if lib_ok and lib_resolved:
                verb = "reconstructed" if lib_changed else "using"
                logger.info(
                    f"restore_backup: {verb} library index save_paths for "
                    f"'{entry.game_name}': {lib_resolved}"
                )
                self._persist_resolved_paths(lib_resolved, lib_entry)
                return lib_resolved

        # ── Tier 4 — fresh auto-detection (same engine as Add Game) ────────
        if lib_entry and (lib_entry.name or lib_entry.exe_path):
            # If the game happens to be running right now — notably true for
            # the "just detected as unknown → add to library → download &
            # restore cloud saves" flow, where the process that triggered
            # detection is still alive at this exact moment — pass its PID
            # through so detect_save_paths's live open-file strategy (exact,
            # mtime-verified) can contribute alongside the static heuristics,
            # instead of Tier 4 relying on heuristics alone even when a much
            # more precise signal is available for free.
            _live_pid = None
            try:
                from core.monitor import get_monitor
                if lib_entry.exe_path:
                    _found_pid = get_monitor().find_pid_by_exe(lib_entry.exe_path)
                    _live_pid = _found_pid if _found_pid else None
            except Exception:
                _live_pid = None
            try:
                from core.save_detector import detect_save_paths
                detected = detect_save_paths(
                    lib_entry.name or entry.game_name,
                    exe_path=lib_entry.exe_path or None,
                    appid=lib_entry.appid or None,
                    pid=_live_pid,
                )
            except Exception as _det_err:
                logger.debug(f"restore_backup: fresh detection failed: {_det_err}")
                detected = []
            if detected:
                logger.info(
                    f"restore_backup: re-detected save_paths on this machine "
                    f"for '{entry.game_name}' (live pid={_live_pid}): {detected}"
                )
                self._persist_resolved_paths(detected, lib_entry)
                return detected

        # ── Tier 5 — last resort: whatever the library already has on file ─
        if lib_entry and lib_entry.save_paths and any(_parent_exists(p) for p in lib_entry.save_paths):
            logger.info(
                f"restore_backup: falling back to library save_paths for "
                f"'{entry.game_name}': {lib_entry.save_paths}"
            )
            return list(lib_entry.save_paths)

        logger.warning(
            f"restore_backup: could not resolve save_paths on this machine for "
            f"'{entry.game_name}' — proceeding with original (possibly stale) "
            f"paths: {resolved}"
        )
        return resolved

    def _persist_resolved_paths(self, paths: list[str], lib_entry,
                                merge: bool = False) -> None:
        """Write freshly-resolved save path(s) back into the library entry so
        future restores/backups — and the Add/Edit Game dialog — reflect them
        immediately (update_game_fields mutates the in-memory entry under lock
        before returning; the disk flush is debounced).

        merge=True: keep the user's existing paths and APPEND the new ones
        (path-normalized dedupe) instead of replacing the list — used for the
        backup's own restored location. merge=False replaces: used when the
        list IS the corrected version of the library's own paths (Tier 3.5)
        or fresh detection with nothing valid on file (Tier 4).

        Keyed on lib_entry.id (the LOCAL library id): a cross-PC backup can
        still carry the originating machine's game_id, which would make an
        update by that id a silent no-op. Skips when nothing would change
        (no redundant write/signal per restore)."""
        if not lib_entry:
            return
        from core.registry_saves import is_registry_path
        from core.zip_guard import save_root_refused
        # (a path a backup from elsewhere named is kept for the game only where saves can be - see save_root_refused)
        paths = [p for p in paths if is_registry_path(p) or not save_root_refused(p)]
        existing = list(lib_entry.save_paths or [])
        if merge and existing:
            def _norm(p: str) -> str:
                if is_registry_path(p):
                    return p.lower()
                return os.path.normcase(os.path.normpath(p))
            seen = {_norm(p) for p in existing}
            new_paths = existing + [p for p in paths if _norm(p) not in seen]
        else:
            # Replace applies to FILESYSTEM paths only: the resolver never
            # re-evaluates registry entries (they're user-relative by
            # nature), so a Tier-4 replace must not wipe them from the
            # library.
            kept_reg = [p for p in existing if is_registry_path(p)
                        and p not in paths]
            new_paths = list(paths) + kept_reg
        if existing == new_paths and getattr(lib_entry, "save_paths_confirmed", False):
            return
        try:
            from core.library import get_library
            get_library().update_game_fields(
                lib_entry.id, save_paths=new_paths, save_paths_confirmed=True, requires_confirmation=False,
            )
        except Exception as _persist_err:
            logger.debug(f"restore_backup: failed to persist resolved paths: {_persist_err}")

    def restore_backup(self, backup_id: str,
                       freeze_pid: int = 0,
                       only_files: set[str] | None = None,
                       lib_game_id: str = "",
                       target_dir: str = "",
                       only_roots: set | None = None,
                       safety_provisional: bool = False) -> RestoreResult:
        """Restore a backup zip to its original save locations or target_dir.

        Files whose content matches the backup are skipped.  Files that
        cannot be written (locked) are recorded in *result.failed* — the
        restore continues with the remaining files.

        Args:
            freeze_pid:  If > 0, suspend this process before writing and
                         resume it after.
            only_files:  If set, only restore these arc_names (used for
                         retrying previously failed files).  Safety backup
                         is skipped when retrying.
            lib_game_id: Optional matching library game ID.
            target_dir:  Optional custom target directory to extract files into
                         (used for orphan backups without library game entry).
            only_roots:  Restore only these zip roots (case-insensitive) —
                         an archive holds one per source folder, and one
                         chosen destination answers for one of them. Applies
                         to the *target_dir* restore, where the user picked
                         the place; a library restore resolves each save
                         path on its own and has nothing to choose between.
            safety_provisional: The pre-restore safety copy (below) is filed
                         pre_confirmation instead of straight into real
                         history. Set True when what's about to be
                         overwritten is itself unverified — a regression or
                         unbacked finding the player chose to restore past
                         (see _restore_after_regression / the regression
                         review panel) — so the discarded state is neither
                         lost (still a real zip, still restorable) nor
                         silently trusted as legitimate history: not
                         uploaded, not counted as real until someone
                         explicitly promotes it, same as every other
                         pre_confirmation backup. False (the default) for an
                         ordinary restore — going back to an earlier save on
                         purpose doesn't make the CURRENT progress suspect,
                         so its safety copy is real backup history
                         immediately, same as it always was.

        Returns:
            RestoreResult with per-file detail.
        """
        entry = self.get_backup(backup_id)
        if not entry:
            logger.error(f"Backup not found: {backup_id}")
            return RestoreResult(success=False, errors=[_say('backup.restore_err_not_found')])

        # ── Chain redirect ──────────────────────────────────────────────────
        # A folder handed over by hand is a COPY of a destination: it holds
        # "AppData/Roaming/Studio/CODE", or "www/save", inside it. Putting the
        # files back where they were copied from would rebuild the copy and
        # leave the game with nothing, so the chain decides where they go —
        # this machine's own profile, or this machine's install folder.
        #
        # Keyed by the archive's top-level name, which is the save folder's
        # name AT BACKUP TIME, so it is read before any path resolution.
        # A list per name, not one entry: two folders of the same game share
        # the same folder NAME as often as not, and it is the chain that tells
        # their archive members apart.
        redirects: dict = {}

        def _add_redirect(key: str, chain: str, dest) -> None:
            if not key or not chain or dest is None:
                return
            parts = _chain_parts(chain)
            if not parts:
                return
            bucket = redirects.setdefault(key, [])
            if any(p == parts and d == dest for p, d in bucket):
                return
            bucket.append((parts, dest))
            logger.info(f"Restore: '{key}' carries {chain} — "
                        f"restoring it to {dest}")

        for _sp in entry.save_paths:
            _chain = entry.content_chain_for(_sp)
            if not _chain:
                continue
            _add_redirect(Path(_sp).name, _chain,
                          chain_destination(_chain, lib_game_id or entry.game_id))

        # An archive's zip is rooted on the name of the folder it was READ
        # from — the user's own shelf name, version and release tags and all
        # ("Example Game v0.760"). save_paths above carries the DESTINATION,
        # whose last component is a different word entirely, so keying the
        # redirect on it alone meant no archive member ever matched one: the
        # extraction fell through to the "single directory" remap and
        # rebuilt the whole recorded chain a second time INSIDE the
        # destination. Key it on what the zip actually says.
        if self.is_orphan_entry(entry):
            _srcs = self.orphan_source_paths(entry)
            if _srcs:
                _dests, _schains, _cchains = self._orphan_targets(entry, _srcs)
                for _src, _dpath, _sch, _cch in zip(_srcs, _dests,
                                                    _schains, _cchains):
                    _ch = _cch or _sch
                    if not _ch:
                        continue
                    _target = chain_destination(_ch, lib_game_id or entry.game_id)
                    if _target is None and _dpath:
                        # A relative chain ("www/save") has no anchor until
                        # there is a game; an absolute destination recorded
                        # on the archive is one. A bare folder NAME is not,
                        # and is never promoted to a path here.
                        _dp = Path(_dpath)
                        if _dp.is_absolute():
                            _target = _dp
                    _add_redirect(Path(_src).name, _ch, _target)
        # Longest chain first: "data/www/save" must be tried before "data".
        for _name in redirects:
            redirects[_name].sort(key=lambda pair: len(pair[0]), reverse=True)

        # ── Cross-machine path resolution ──────────────────────────────────────
        # Backups made on another PC/account carry save_paths from that
        # machine's user profile (e.g. C:\Users\OldUser\…), which don't exist
        # here. We've already identified the *game* correctly (entry.game_id
        # matched a library entry) — so we resolve the right path for *this*
        # user too, instead of giving up. See _resolve_cross_machine_paths().
        try:
            resolved_paths = self._resolve_cross_machine_paths(entry, lib_game_id)
            if resolved_paths != entry.save_paths:
                from dataclasses import replace as _dc_replace
                entry = _dc_replace(entry, save_paths=resolved_paths)
        except Exception as _path_err:
            logger.debug(f"restore_backup path-resolution failed: {_path_err}")

        # ── Hard safety gate ────────────────────────────────────────────────
        # If resolution above still leaves a path pointing at a DIFFERENT
        # user's profile, extraction must never target it: Path.mkdir(parents=
        # True) would silently fabricate a fake "C:\Users\OldUser\..." tree
        # that isn't this machine's real profile, the write would report
        # success, and the actual game (reading its real current-user
        # profile) would never see the restored files — a "nothing happened"
        # outcome with no error anywhere. Any such path is dropped; if that
        # empties save_paths entirely, the whole restore redirects to the
        # same internal-export fallback used when a backup has no save_paths
        # at all, and the caller is told so via used_fallback_dir.
        _current_user = Path.home().name
        _safe_paths = [p for p in entry.save_paths if not _is_foreign_user_path(p, _current_user)]
        if entry.save_paths and not _safe_paths:
            logger.warning(
                f"restore_backup: every save_path for '{entry.game_name}' still "
                f"points at another user's profile after resolution — refusing "
                f"to fabricate it; restoring to internal export folder instead. "
                f"Original paths: {entry.save_paths}"
            )
            from dataclasses import replace as _dc_replace
            entry = _dc_replace(entry, save_paths=[])
        elif len(_safe_paths) != len(entry.save_paths):
            from dataclasses import replace as _dc_replace
            entry = _dc_replace(entry, save_paths=_safe_paths)

        saved_zip_path = Path(entry.zip_path)
        if not saved_zip_path.exists():
            logger.error(f"Backup zip missing: {saved_zip_path}")
            return RestoreResult(success=False, errors=[_say('backup.restore_err_zip_missing')])

        # Copy zip to temp to protect from _enforce_limits deletion.
        # Use TemporaryDirectory as context manager to guarantee cleanup
        # even if shutil.copy2 or any later step fails.
        import tempfile
        _restore_tmp_ctx = tempfile.TemporaryDirectory(prefix="savesync_restore_")
        try:
            _restore_tmp = Path(_restore_tmp_ctx.name)
            _restore_zip = _restore_tmp / saved_zip_path.name
            shutil.copy2(saved_zip_path, _restore_zip)
        except Exception as e:
            _restore_tmp_ctx.cleanup()
            logger.error(f"Failed to prepare restore temp dir: {e}")
            return RestoreResult(success=False, errors=[f"Temp copy failed: {e}"])

        # ── Pre-restore safety backup (skip when retrying failed files) ───────
        is_retry = only_files is not None
        if not is_retry and entry.save_paths:
            from core.registry_saves import is_registry_path as _is_reg
            from core.registry_saves import registry_key_exists as _reg_exists
            valid = [p for p in entry.save_paths
                     if (_reg_exists(p) if _is_reg(p) else Path(p).exists())]
            # What is about to be overwritten is the redirect target, not the
            # folder the files were copied from — so that is what needs the
            # safety copy.
            for _pairs in redirects.values():
                for _parts, _dest in _pairs:
                    try:
                        if _dest.exists() and str(_dest) not in valid:
                            valid.append(str(_dest))
                    except OSError:
                        pass
            # Only when the copy would hold something no backup already does,
            # and not while the player is still stepping through restore
            # points — see _pre_restore_skip_reason. force=True below is for
            # the WRITE (no debounce, no regression hold-back); whether to
            # write at all is decided here.
            _skip_safety = self._pre_restore_skip_reason(
                (entry.game_id, lib_game_id), valid) if valid else ""
            if _skip_safety:
                logger.info(f"Pre-restore safety backup skipped for "
                            f"'{entry.game_name}': {_skip_safety}")
            if valid and not _skip_safety:
                _exe = ""
                _game = None
                try:
                    from core.library import get_library
                    _game = get_library().get_by_id(entry.game_id)
                    if _game:
                        _exe = _game.exe_path
                except Exception:
                    pass
                _cfn = _game.computed_folder_name if _game else None
                safety = self.create_backup(
                    entry.game_id, entry.game_name, valid,
                    exe_path=_exe,
                    note=i18n.t('backup.pre_restore_safety'), force=True,
                    computed_folder_name=_cfn,
                    pre_confirmation=safety_provisional,
                )
                if not safety:
                    logger.warning(f"Pre-restore safety backup failed for '{entry.game_name}' — proceeding with restore")
                else:
                    # A dedicated marker, not the (locale-baked, so unsafe
                    # to match on) note string. Always — not only when the
                    # copy is also provisional: an ordinary restore's safety
                    # copy used to join the main history as a plain backup, so
                    # it counted against the limits, could be picked as "the
                    # newest" and was uploaded as if it were real progress.
                    # Marked, it is the branch's (see is_side_backup) — and it
                    # is what tells discard/promote_pre_confirmation_backups
                    # apart from the OTHER reason a backup ends up
                    # pre_confirmation here (create_backup's own notif_gated
                    # captures of the state being rejected THIS restore).
                    # Those two do NOT share a lifecycle — a safety copy is a
                    # distinct vintage from a PAST restore and must survive a
                    # LATER, unrelated restore's own discard call, exactly the
                    # data loss this marker exists to prevent.
                    self.mark_pre_restore_safety(safety.backup_id)

        zip_path = _restore_zip
        if not zip_path.exists():
            # Let the finally block handle cleanup via _restore_tmp_ctx
            return RestoreResult(success=False, errors=[_say('backup.restore_err_zip_removed')])

        result = RestoreResult(success=True)
        frozen = False
        from core.zip_guard import UnsafeArchive, check_archive, read_member

        try:
            with zipfile.ZipFile(zip_path, "r") as zf:
                # Before anything is unpacked: an archive that would unpack to
                # more than any backup can hold (a zip bomb - from the cloud, a
                # friend, an archive added by hand) is refused here, whole. Every
                # member is then read in bounded pieces (read_member), never the
                # way zf.read takes it: all at once.
                check_archive(zf)
                # ── Registry state first (independent of filesystem targets) ──
                # __registry__/ members are re-imported into HKCU (validated
                # inside import_registry_tree) and EXCLUDED from the file
                # extraction below.
                from core.registry_saves import (arc_name_is_registry,
                                                 is_registry_path as _is_reg,
                                                 import_registry_tree,
                                                 export_registry_key,
                                                 registry_arc_name)
                from core.zip_guard import forbidden_destination, member_refusal

                # ── What this restore will not write ──────────────────────
                # An archive is not always one this PC made: it comes from
                # another PC, a friend, or by hand, and says itself what it
                # holds and where it goes. Programs and scripts are never a
                # save (member_refusal), and nothing lands outside the game's
                # own save folders (checked where each one is worked out).
                # Left out one by one and reported: the saves still come back.
                _refusals = {a: why for a in zf.namelist()
                             if not a.endswith("/") and not arc_name_is_registry(a)
                             for why in [member_refusal(a)] if why}

                def _leave_out(arc: str, why: str) -> None:
                    result.refused.append(arc)
                    logger.warning(f"Restore of {backup_id}: left out {arc!r}, {why}")  # i18n-ignore (log text)

                reg_members = [a for a in zf.namelist() if arc_name_is_registry(a)]
                if reg_members:
                    reg_targets = {registry_arc_name(rp): rp
                                   for rp in entry.save_paths if _is_reg(rp)}
                    # The keys this restore may write: the ones the game keeps
                    # its saves in as THIS library records it, and the backup's
                    # own when this PC made it. A key named only by the archive
                    # (another PC's index, a friend's copy, the payload's own
                    # "key") is not enough: an import replaces that key's whole
                    # tree, and every program keeps its settings under
                    # HKCU\Software.
                    _lib_for_reg = _library_entry(lib_game_id or entry.game_id)
                    _own_keys = {_registry_key_norm(rp)
                                 for rp in ((_lib_for_reg.save_paths or []) if _lib_for_reg else [])
                                 if _is_reg(rp)}
                    # "Made on this PC" is told by the row's origin, which only this machine's own backups carry as
                    # "local" (a download is stamped with its provider, a friend's backup with "p2p") - not by its
                    # machine_id, which every row states for itself and every offer and export shows to others.
                    if (entry.origin or "local") == "local":
                        _own_keys |= {_registry_key_norm(rp)
                                      for rp in entry.save_paths if _is_reg(rp)}
                    # A key this library does not list for the game yet - it never ran on this PC, so detection
                    # never saw the key - comes back from another PC's or a friend's backup when it is named after
                    # the game as this PC records it (key_named_for_game), and is then listed for it.
                    from core.registry_saves import key_named_for_game
                    _terms = _registry_terms(_lib_for_reg) if _lib_for_reg else []
                    for arc in reg_members:
                        if only_files is not None and arc not in only_files:
                            continue
                        target = reg_targets.get(arc.replace("\\", "/"))
                        if target is None:
                            # Older/foreign entry without the virtual path
                            # recorded: fall back to the payload's own key
                            # (import re-validates it against the same
                            # HKCU\Software gate either way).
                            try:
                                import json as _json
                                _doc = _json.loads(read_member(zf, arc))
                                target = "registry:" + str(_doc.get("key", ""))
                            except Exception:
                                result.failed.append(arc)
                                result.errors.append(
                                    _say('backup.restore_err_registry_payload', name=arc))
                                continue
                        named = False
                        if _registry_key_norm(target) not in _own_keys:
                            if not (_terms and key_named_for_game(target, _terms)):
                                _leave_out(arc, f"the registry key {target!r} is not one this game keeps its saves in")  # i18n-ignore (log text)
                                continue
                            named = True
                        data = read_member(zf, arc)
                        try:
                            if export_registry_key(target) == data:
                                result.skipped.append(arc)   # already identical
                                continue
                        except Exception:
                            pass
                        if import_registry_tree(target, data):
                            result.restored.append(arc)
                            if named:      # (listed for the game from now on: backed up here, restored as its own)
                                try:
                                    self._persist_resolved_paths([target], _lib_for_reg, merge=True)
                                except Exception as e:
                                    logger.debug(f"Could not list the registry key for the game: {e}")
                        else:
                            result.failed.append(arc)
                            result.errors.append(
                                _say('backup.restore_err_registry_import', name=arc))

                fs_save_paths = [p for p in entry.save_paths if not _is_reg(p)]
                if target_dir:
                    target_path = Path(target_dir)
                    target_path.mkdir(parents=True, exist_ok=True)
                    # The chosen folder may already BE part of the tree the
                    # archive reproduces — the picker opens on the source
                    # folder, so the plainest gesture used to write
                    # <source>/<source>/... Worked out per zip root: one
                    # archive holds one per source folder, and a target that
                    # continues one of them says nothing about the others.
                    _interiors = self._archive_interiors(entry, zf.namelist())
                    _prefixes: dict = {}

                    def _prefix_for(_root: str) -> list:
                        _key = _root.casefold()
                        if _key not in _prefixes:
                            _inner = _interiors.get(_key, "")
                            _pfx = restore_arc_prefix(target_dir, _root, _inner)
                            if not _pfx:
                                # Nothing in the chosen folder's NAME says what
                                # it is, but what is INSIDE it can: when the
                                # first folder of the structure (www, of
                                # www/save) is already there, this is the
                                # game's own folder, and the files belong
                                # beneath it — not under a copy of the folder
                                # they were handed over in.
                                _first = (_chain_parts(_inner) or [""])[0]
                                if _first and (target_path / _first).is_dir():
                                    _pfx = [_root]
                            _prefixes[_key] = _pfx
                        return _prefixes[_key]

                    _want = ({str(r).casefold() for r in only_roots}
                             if only_roots else None)
                    _target_files = [a for a in zf.namelist()
                                     if not a.endswith('/')
                                     and not arc_name_is_registry(a)
                                     and (_want is None
                                          or (_chain_parts(a)[:1] or [""])[0]
                                          .casefold() in _want)]
                    for arc_name in _target_files:
                        if arc_name in _refusals:
                            _leave_out(arc_name, _refusals[arc_name])
                            continue
                        _parts = _chain_parts(arc_name)
                        _rel = (strip_arc_prefix(arc_name, _prefix_for(_parts[0]))
                                if len(_parts) > 1 else arc_name)
                        dest = target_path / _rel
                        if not _is_relative_to(dest.resolve(), target_path.resolve()):
                            continue
                        if forbidden_destination(dest.resolve()):
                            _leave_out(arc_name, "it would land in Windows' folder or the Start Menu")  # i18n-ignore (log text)
                            continue
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        self._write_restore_file(dest, read_member(zf, arc_name), arc_name, result)
                    result.used_fallback_dir = str(target_path)
                    logger.info(f"Orphan backup restored directly to target_dir: {target_path}")
                elif not fs_save_paths:
                    _fb_name = backup_id if is_safe_backup_id(backup_id) else \
                        "".join(c if c.isalnum() or c in "_-" else "_" for c in str(backup_id))[:160]
                    fallback = BACKUP_DIR / f"restored_{_fb_name}"      # (never a way out of the archive)
                    _fallback_files = [a for a in zf.namelist()
                                       if not a.endswith('/')
                                       and not arc_name_is_registry(a)]
                    if _fallback_files:
                        fallback.mkdir(parents=True, exist_ok=True)
                        result.used_fallback_dir = str(fallback)
                        for arc_name in _fallback_files:
                            if arc_name in _refusals:
                                _leave_out(arc_name, _refusals[arc_name])
                                continue
                            dest = fallback / arc_name
                            if not _is_relative_to(dest.resolve(), fallback.resolve()):
                                continue
                            dest.parent.mkdir(parents=True, exist_ok=True)
                            self._write_restore_file(dest, read_member(zf, arc_name), arc_name, result)
                        logger.warning(f"No save_paths — restored to {fallback}")
                else:
                    # ── Build work list ───────────────────────────────────
                    save_parents = [Path(sp).parent for sp in fs_save_paths]
                    # Build lookup: folder name → parent, preferring the first
                    # save_path whose final component matches the archive root.
                    # Use (name, full_path) to disambiguate when multiple save
                    # paths share the same folder name.
                    _sp_lookup: dict[str, Path] = {}
                    for sp, parent in zip(fs_save_paths, save_parents):
                        sp_name = Path(sp).name
                        if sp_name not in _sp_lookup:
                            _sp_lookup[sp_name] = parent

                    # Cross-machine rename remap target: archive roots carry
                    # the save folder's name AT BACKUP TIME. When resolution
                    # redirected the restore to a folder with a DIFFERENT
                    # name (re-detected here, or taken from the library),
                    # no lookup entry matches — extracting via the fallback
                    # parent would fabricate the OLD folder name next to
                    # the real one. With exactly one directory save_path
                    # the mapping is unambiguous: strip the stale root and
                    # extract INTO that directory instead.
                    _single_dir_target: Optional[Path] = None
                    if len(fs_save_paths) == 1:
                        _sp0 = Path(fs_save_paths[0])
                        if _sp0.is_dir() or (not _sp0.exists() and not _sp0.suffix):
                            _single_dir_target = _sp0

                    # What that stale root has to shed besides its own name: the
                    # resolved folder IS the end of the structure the archive
                    # records ("www/save"), so landing the members beneath it
                    # as they stand would rebuild that structure a second time
                    # inside itself — www/save/www/save/…
                    _single_interiors = (
                        self._archive_interiors(entry, zf.namelist())
                        if _single_dir_target is not None else {})
                    _single_prefixes: dict = {}

                    def _single_prefix(_root: str) -> list:
                        _k = _root.casefold()
                        if _k not in _single_prefixes:
                            _single_prefixes[_k] = restore_arc_prefix(
                                str(_single_dir_target), _root,
                                _single_interiors.get(_k, "")) or [_root]
                        return _single_prefixes[_k]

                    work: list[tuple[Path, bytes, str]] = []

                    # Where a file may land: inside one of the game's save
                    # folders, at a save path that is a single file, or where
                    # a chain sends it. Not beside them: a name the archive
                    # gives that matches no save folder used to land in the
                    # save folder's PARENT - often the game's own folder, where
                    # a winmm.dll is loaded at the next launch and RPG Maker
                    # runs www/js, Ren'Py the .rpy files in game/.
                    _landing = [Path(sp) for sp in fs_save_paths]
                    _landing += [_t for _pairs in redirects.values() for _p, _t in _pairs]
                    if _single_dir_target is not None:
                        _landing.append(_single_dir_target)
                    _landing_resolved = []
                    from core.zip_guard import save_root_refused
                    for _r in _landing:
                        # (a backup made elsewhere says where its saves go: a drive's root, the user's own
                        # folder or a place where files run by themselves is never one of them)
                        if save_root_refused(_r):
                            logger.warning(f"Restore of {backup_id}: {_r} is not a place saves can go - left out")
                            continue
                        try:
                            _landing_resolved.append(_r.resolve())
                        except (OSError, RuntimeError):
                            pass

                    for arc_name in zf.namelist():
                        if arc_name.endswith('/'):
                            continue
                        if arc_name_is_registry(arc_name):
                            continue    # already handled above
                        # If retrying, only process the specified files
                        if only_files is not None and arc_name not in only_files:
                            continue
                        if arc_name in _refusals:
                            _leave_out(arc_name, _refusals[arc_name])
                            continue

                        # Sanitize arc_name to prevent zip slip (path traversal)
                        arc_name_clean = Path(arc_name).as_posix()
                        if ('..' in arc_name_clean.split('/')
                                or arc_name_clean.startswith('/')
                                or (len(arc_name_clean) >= 2 and arc_name_clean[1] == ':')):
                            logger.warning(f"Skipping suspicious archive entry: {arc_name}")
                            continue
                        arc_path = Path(arc_name_clean)
                        # Match the archive's top-level directory to the correct
                        # save_path parent.  Falls back to the first parent.
                        restore_root = save_parents[0]
                        dest = None
                        if arc_path.parts:
                            # The chain decides first: these files describe a
                            # destination, and the copy they came from is not it.
                            _rest = arc_path.parts[1:]
                            for _cparts, _target in redirects.get(arc_path.parts[0], ()):
                                _head = [p.casefold() for p in _rest[:len(_cparts)]]
                                if _head == [c.casefold() for c in _cparts] \
                                        and len(_rest) > len(_cparts):
                                    restore_root = _target
                                    dest = _target.joinpath(*_rest[len(_cparts):])
                                    break
                        if dest is None and arc_path.parts:
                            matched_parent = _sp_lookup.get(arc_path.parts[0])
                            if matched_parent is not None:
                                restore_root = matched_parent
                            elif _single_dir_target is not None and len(arc_path.parts) > 1:
                                # Renamed-folder remap (see _single_dir_target
                                # above): drop the stale root component and
                                # land inside the resolved directory.
                                restore_root = _single_dir_target
                                dest = _single_dir_target / strip_arc_prefix(
                                    arc_name_clean,
                                    _single_prefix(arc_path.parts[0]))
                        if dest is None:
                            dest = restore_root / arc_path
                        if not _is_relative_to(dest.resolve(), restore_root.resolve()):
                            continue
                        _dest_res = dest.resolve()
                        if not any(_dest_res == _r or _is_relative_to(_dest_res, _r)
                                   for _r in _landing_resolved):
                            _leave_out(arc_name, "it would land outside the game's save folders")  # i18n-ignore (log text)
                            continue
                        if forbidden_destination(_dest_res):
                            _leave_out(arc_name, "it would land in Windows' folder or the Start Menu")  # i18n-ignore (log text)
                            continue

                        backup_data = read_member(zf, arc_name)

                        # Skip identical files
                        if dest.exists():
                            try:
                                if self._content_hash(dest.read_bytes()) == self._content_hash(backup_data):
                                    result.skipped.append(arc_name)
                                    continue
                            except OSError:
                                pass

                        work.append((dest, backup_data, arc_name))

                    if not work:
                        result.success = True
                        if not target_dir:
                            self.note_restore(entry.game_id, lib_game_id)
                        self.backup_restored.emit(entry.game_id)
                        self._tell_left_out(entry, result)
                        return result

                    # ── Freeze if requested ───────────────────────────────
                    if freeze_pid > 0:
                        # The backup entry records the executable this game
                        # ran as. Handing it over means the suspension can
                        # still be attributed later even if the process table
                        # will not answer questions about the pid right now.
                        frozen = _suspend_process(freeze_pid, entry.exe_path or "")
                        result.process_frozen = frozen
                        if frozen:
                            logger.info(f"Suspended process {freeze_pid}")

                    # ── Write each file independently ─────────────────────
                    for dest, backup_data, arc_name in work:
                        self._write_restore_file(dest, backup_data, arc_name, result)

            if result.failed:
                result.success = False
                logger.warning(
                    f"Restore partial for {backup_id}: "
                    f"{len(result.restored)} ok, {len(result.failed)} failed"
                )
            else:
                logger.info(
                    f"Restore complete for {backup_id}: "
                    f"{len(result.restored)} written, {len(result.skipped)} skipped"
                )

            # A restore into a folder the player picked leaves the game's own
            # saves alone, so it is not "the last restore" of the game.
            if not target_dir:
                self.note_restore(entry.game_id, lib_game_id)
            self.backup_restored.emit(entry.game_id)
            self._tell_left_out(entry, result)
            return result

        except UnsafeArchive as e:
            # (Before BadZipFile, which it is a kind of: "corrupt" would hide what it is.)
            logger.warning(f"Restore of {backup_id} refused, a possible zip bomb: {e}")  # i18n-ignore (log text)
            _msg = _say('backup.restore_err_unsafe_archive')
            self._emit_restore_blocked(entry.game_name, _msg)
            return RestoreResult(success=False, errors=[_msg])
        except zipfile.BadZipFile:
            return RestoreResult(success=False, errors=[_say('backup.restore_err_zip_corrupt')])
        except Exception as e:
            logger.error(f"Restore failed: {e}")
            return RestoreResult(success=False, errors=[str(e)])
        finally:
            if frozen and freeze_pid > 0:
                if _resume_process(freeze_pid):
                    logger.info(f"Resumed process {freeze_pid}")
                else:
                    logger.warning(f"Process {freeze_pid} no longer exists (crashed or killed during restore)")
            try:
                _restore_tmp_ctx.cleanup()
            except Exception:
                pass

    def _emit_restore_blocked(self, game_name: str, message: str) -> None:
        try:
            self.restore_blocked.emit(game_name or "", message)
        except Exception:
            logger.debug("Could not report a blocked restore", exc_info=True)

    def _tell_left_out(self, entry: BackupEntry, result: RestoreResult) -> None:
        """Tell the player what a restore left out (see RestoreResult.refused):
        an archive that carries a program, or a file meant for outside the save
        folders, is not one to trust blindly - and they should hear it."""
        if not result.refused:
            return
        names = [Path(a.replace("\\", "/")).name or a for a in result.refused]
        shown = ", ".join(names[:3]) + (f" (+{len(names) - 3})" if len(names) > 3 else "")
        self._emit_restore_blocked(
            entry.game_name,
            _say('backup.restore_left_out', count=len(names), files=shown))

    def _write_restore_file(self, dest: Path, data: bytes, arc_name: str,
                            result: RestoreResult):
        """Atomic write of one file.  Records outcome in *result*; never raises."""
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp_dest = dest.with_suffix(dest.suffix + ".restore_tmp")
            try:
                tmp_dest.write_bytes(data)
                tmp_dest.replace(dest)
                result.restored.append(arc_name)
            except PermissionError as e:
                if tmp_dest.exists():
                    try: tmp_dest.unlink()
                    except OSError: pass
                result.failed.append(arc_name)
                result.errors.append(f"{arc_name}: {e}")
            except Exception as e:
                if tmp_dest.exists():
                    try: tmp_dest.unlink()
                    except OSError: pass
                result.failed.append(arc_name)
                result.errors.append(f"{arc_name}: {e}")
        except Exception as e:
            result.failed.append(arc_name)
            result.errors.append(f"{arc_name}: {e}")

    def _migrate_old_backup_folders(
        self,
        game_id: str,
        current_folder: str,
        name_history: list[str],
        exe_path: str = "",
    ) -> None:
        """Move backup zips from old-name subdirs into *current_folder*.

        Called whenever the game's computed_folder_name changes (rename).
        Skips any folder that IS the current folder or that doesn't exist.
        Updates zip_path in all in-memory index entries that were moved.
        """
        from core.constants import get_folder_name_for_save
        current_dir = BACKUP_DIR / current_folder
        seen_old: set[str] = set()

        # Candidate old folders: names reconstructed from display-name history,
        # PLUS actual past folder names (folder_history) which preserve any
        # disambiguation suffix a display name can't reproduce.
        candidate_folders = [get_folder_name_for_save(n, exe_path, game_id) for n in name_history]
        try:
            from core.library import get_library as _gl
            _entry = _gl().get_by_id(game_id)
            if _entry is not None:
                candidate_folders += list(_entry.folder_history or [])
        except Exception:
            pass

        for old_folder in candidate_folders:
            if not old_folder or old_folder == current_folder or old_folder in seen_old:
                continue
            seen_old.add(old_folder)
            # Skip folders still owned by a different live game. A disambiguated
            # game (folder "Foo_2") keeps the un-suffixed base ("Foo") in its
            # name_history, but "Foo" may be another game's active folder. The
            # zip glob below is game_id-scoped so nothing is stolen, but this
            # also avoids the wasteful scan and any cleanup on a shared dir.
            try:
                from core.library import get_library
                if get_library().folder_name_in_use_by_other(old_folder, game_id):
                    continue
            except Exception:
                pass
            self._move_game_zips(game_id, old_folder, current_folder)

        # Persist updated paths
        self._save_index()

    def _migrate_stale_backup_folders(self, game_id: str, current_folder: str) -> int:
        """Move this game's zips that still live under an OLD folder name.

        Unlike ``_migrate_old_backup_folders`` — which reconstructs candidate
        old folders from name_history — this reads the ACTUAL index: every
        entry for *game_id* whose zip sits in a folder other than
        *current_folder* is relocated there. Covers renames that were never
        recorded in name_history (e.g. computed_folder_name changed by the
        library) and callers that don't pass name_history at all (Backup All).

        Returns how many zips were relocated.
        """
        from core.library import get_library
        with _index_lock:
            own = [b for b in self._index if b.game_id == game_id]
        stale_folders: set[str] = set()
        for b in own:
            folder = self._game_folder_for_entry(b)
            if folder and folder != current_folder:
                stale_folders.add(folder)

        moved = 0
        emptied: list[str] = []
        for old_folder in sorted(stale_folders):
            # Never steal a folder that is still another live game's home.
            try:
                if get_library().folder_name_in_use_by_other(old_folder, game_id):
                    continue
            except Exception:
                pass
            n = self._move_game_zips(game_id, old_folder, current_folder)
            if n:
                emptied.append(old_folder)
            moved += n
        if moved:
            # A relocation is not news for the provider: writing every index
            # back as "unpublished" made one moved game flag the whole library.
            # Nor is it news for any other game's index, so only the folders
            # the zips left and reached are written.
            self._save_folder_indexes([current_folder, *emptied])
        return moved

    def consolidate_game_folder(self, game_id: str, current_folder: str) -> int:
        """Public face of the index-driven folder move, for callers that must
        not depend on a backup being written to get it (a sync that finds
        the saves unchanged never reaches create_backup). Returns how many
        zips were relocated."""
        if not game_id or not current_folder:
            return 0
        return self._migrate_stale_backup_folders(game_id, current_folder)

    def _move_game_zips(self, game_id: str, old_folder: str,
                        current_folder: str) -> int:
        """Move *game_id*'s zips out of *old_folder* into *current_folder*.

        Only this game's zips move (the glob is id-scoped), so a folder shared
        with another game keeps its files. The old index.json goes only once
        no zip at all is left there — anything remaining is somebody else's
        history and its index still describes it.

        Returns how many zips were relocated; does NOT persist the index (the
        callers batch that).
        """
        old_dir = BACKUP_DIR / old_folder
        current_dir = BACKUP_DIR / current_folder
        if not old_dir.is_dir():
            return 0
        # A backup's file is named after its backup_id, which embeds the
        # game_id that was current WHEN it was created — that may differ from
        # today's game_id (library id can change). So besides the id-scoped
        # glob, also move the exact files the index points at in old_folder.
        targets: dict[str, Path] = {}
        for zip_file in old_dir.glob(f"{game_id}_*.zip"):
            targets[zip_file.name] = zip_file
        with _index_lock:
            for entry in self._index:
                if entry.game_id != game_id:
                    continue
                p = Path(entry.zip_path)
                if p.parent == old_dir and p.name not in targets:
                    targets[p.name] = p
        moved = 0
        for zip_file in targets.values():
            dest = current_dir / zip_file.name
            try:
                current_dir.mkdir(parents=True, exist_ok=True)
                shutil.move(str(zip_file), str(dest))
                logger.info(f"Migrated backup {zip_file.name}: {old_folder} → {current_folder}")
                with _index_lock:
                    for entry in self._index:
                        if Path(entry.zip_path).name == zip_file.name:
                            entry.zip_path = str(dest)
                moved += 1
            except Exception as e:
                logger.warning(f"Failed to migrate {zip_file}: {e}")

        if moved and not list(old_dir.glob("*.zip")):
            # The saves left: the card that describes them goes with them (core.archive_games).
            from core.archive_games import move_card
            move_card(old_folder, current_folder)
        old_index = old_dir / "index.json"
        if old_index.exists():
            try:
                if not list(old_dir.glob("*.zip")):
                    old_index.unlink(missing_ok=True)
                    if not any(old_dir.iterdir()):
                        old_dir.rmdir()
            except Exception:
                pass
        return moved

    def relocate_game_backups(self, game_id: str, old_folder: str,
                              new_folder: str) -> int:
        """Re-home a game's local backups into *new_folder*.

        For a folder change that must NOT go through folder_history — the
        homonym case, where the old folder is a name shared with a DIFFERENT
        game and the history-driven migration would later treat that shared
        folder as ex-mine. Here the old folder is named explicitly and only
        once.

        Returns how many zips were relocated.
        """
        if not game_id or not old_folder or old_folder == new_folder:
            return 0
        moved = self._move_game_zips(game_id, old_folder, new_folder)
        if moved:
            self._save_game_index(game_id)
            self._save_index()
        return moved

    def apply_game_rename(self, game_id: str, game_name: str,
                          current_folder: str) -> bool:
        """A game's title — and with it its backup folder — has changed.

        Nothing else notices. A rename writes no backup, and a backup is the
        only thing that used to carry a folder move, a new title or a fresh
        "publish me" flag into the index, so the provider kept the old folder
        and the old name for as long as the saves stayed untouched, and a
        sync that finally ran met an empty folder under the new name.

        Done here, right when it happens: the zips move into the new folder,
        every row of this game takes the new title, and the index is marked as
        not yet published — which is what lets a sweep, an exit-time sync or
        the sync page have a reason to go for a game whose SAVES have not
        moved. Returns True when there was anything of this game to update.
        """
        if not game_id or not current_folder:
            return False
        # Index-driven, not name_history-driven: it moves exactly the zips this
        # game's rows point at, and — unlike _migrate_old_backup_folders — does
        # not re-save (and so re-flag) every other game's index on the way.
        self._migrate_stale_backup_folders(game_id, current_folder)
        touched = False
        with _index_lock:
            for b in self._index:
                if b.game_id != game_id:
                    continue
                touched = True
        if touched:
            # retitle_rows writes the index when a title or history moved; a
            # folder move alone still has to be written and flagged.
            if not self.retitle_rows(game_id, game_name):
                # Marks the rows unpublished as a side effect of every index write.
                self._save_game_index(game_id)
        return touched

    @staticmethod
    def _library_name_history(game_id: str) -> list:
        """The game's own name_history, or [] when it is not in the library."""
        try:
            from core.library import get_library
            g = get_library().get_by_id(game_id)
            return list(g.name_history or []) if g is not None else []
        except Exception:
            return []

    def retitle_rows(self, game_id: str, game_name: str) -> bool:
        """Give every row of *game_id* the game's current title and its name
        history — and write the index (so it is published) only when a row
        actually changed.

        The rows carry the title the game had when each backup was taken, and
        nothing rewrote them when the game was renamed by an older version, or
        when an index that still named it as it was came back in a sync. The
        Backups page titles a group by its rows, so the old name kept showing.
        The title a row replaces is not lost: it joins the row's name_history,
        the same list the game itself keeps.
        """
        from core.library import reference_history
        if not game_id or not game_name:
            return False
        lib_history = self._library_name_history(game_id)
        changed = False
        with _index_lock:
            for b in self._index:
                if b.game_id != game_id:
                    continue
                history = reference_history(
                    b.name_history, [b.game_name], lib_history, current=game_name)
                if b.game_name != game_name or list(b.name_history or []) != history:
                    b.name_history = history
                    b.game_name = game_name
                    changed = True
        if changed:
            self._save_game_index(game_id)
        return changed

    def retitle_rows_from_library(self) -> int:
        """retitle_rows for every library game whose backups still carry
        another title. Returns how many games were corrected."""
        try:
            from core.library import get_library
            names = {g.id: g.name for g in get_library().all_games() if g.name}
        except Exception:
            return 0
        with _index_lock:
            stale = {b.game_id for b in self._index if b.game_id in names}
        return sum(1 for gid in stale if self.retitle_rows(gid, names[gid]))

    def merge_row_names_into_library(self) -> int:
        """Put the names the backups remember for a game onto the game's own
        name_history, where they are missing. One list, seen from two sides —
        the library entry on this machine, the rows in the index — and a side
        that lost a name (an entry renamed before it had a history, an index
        that arrived from another machine) is repaired from the other. The
        older names go first, the current one stays last. Returns how many
        games gained a name."""
        from core.library import merge_name_histories
        try:
            from core.library import get_library
            lib = get_library()
            games = {g.id: g for g in lib.all_games()}
        except Exception:
            return 0
        found: dict = {}
        with _index_lock:
            for b in self._index:
                if b.game_id in games:
                    found.setdefault(b.game_id, []).extend(
                        list(b.name_history or []) + [b.game_name])
        changed = 0
        for gid, names in found.items():
            g = games[gid]
            merged = merge_name_histories(names, g.name_history, current=g.name)
            if merged != list(g.name_history or []):
                lib.update_game_fields(gid, name_history=merged)
                changed += 1
        return changed

    def delete_backup(self, backup_id: str) -> bool:
        entry = self.get_backup(backup_id)
        if not entry:
            return False
        game_id = entry.game_id
        folder_hint = self._game_folder_for_entry(entry)
        try:
            p = Path(entry.zip_path)
            if p.exists():
                p.unlink()
        except Exception:
            pass
        with _index_lock:
            self._index = [b for b in self._index if b.backup_id != backup_id]
        self._save_game_index(game_id, _folder_hint=folder_hint)
        self._record_deleted(game_id, [backup_id])
        self.backup_deleted.emit(backup_id)
        return True

    def _mark_synced(self, backup_id: str, provider_id: str):
        """Mark a backup as synced to a provider (updates the original in _index)."""
        game_id = None
        with _index_lock:
            for entry in self._index:
                if entry.backup_id == backup_id:
                    synced = entry.cloud_metadata.get("synced_to", [])
                    if provider_id not in synced:
                        synced.append(provider_id)
                        entry.cloud_metadata["synced_to"] = synced
                    game_id = entry.game_id
                    break
        # Write to disk outside the lock to reduce contention
        if game_id is not None:
            self._save_game_index(game_id, mark_unpublished=False)

    def resolve_pre_confirmation_backups(self, game_id: str,
                                         discarded_paths: list[str] = None,
                                         note: str = "",
                                         promote_rest: bool = True) -> tuple[int, int]:
        """Resolve every temporary (pre-confirmation) backup of *game_id*
        after a confirmation round — per PATH, not all-or-nothing for the
        whole game.

        A single confirmation round can accept some detected paths and
        delete others at the same time (the auto-scan dialog lets the user
        pick per path). Blanket-promoting every pre-confirmation backup in
        that case would keep session backups for paths the user just
        rejected; blanket-discarding would just as wrongly throw away
        backups for paths the user kept. So each backup is judged by which
        paths it actually covers (BackupEntry.save_paths): a backup that
        covers ANY path in *discarded_paths* is discarded (per the
        confirmation contract — a rejected detection's session backups go
        with it); every other pre-confirmation backup for this game is
        promoted to definitive history, same as promote_pre_confirmation_backups.

        With *promote_rest* False the non-discarded backups are left
        provisional (only the ones covering *discarded_paths* are dropped) —
        used when rows are deleted outside a full confirmation, so the
        surviving detections stay pending until the user actually confirms them.

        An identity_pending backup (see create_backup's own
        identity_alternates) is never touched here, promoted or
        discarded, even if its own paths happen to appear in
        *discarded_paths* — this method resolves a PATH confirmation
        round, and that is a different question from the identity one,
        answered only at main_window's actual identity-resolution call
        sites. Same for notif_gated (an unresolved regression/unbacked
        capture — see mark_notif_gated) and pre_restore_safety (a past
        restore's own rejected safety copy — see mark_pre_restore_safety):
        both independent reasons, both answered elsewhere, neither this
        path confirmation's call to make even if their save_paths happen
        to overlap with *discarded_paths*.

        Returns (promoted_count, discarded_count).
        """
        from core.registry_saves import is_registry_path

        def _norm(p: str) -> str:
            if is_registry_path(p):
                return p.lower()
            return os.path.normcase(os.path.normpath(p))

        discarded_set = {_norm(p) for p in (discarded_paths or [])}
        to_discard: list[str] = []
        promoted = 0
        with _index_lock:
            for entry in self._index:
                if entry.game_id != game_id:
                    continue
                meta = entry.cloud_metadata or {}
                if (not meta.get("pre_confirmation") or meta.get("identity_pending")
                        or meta.get("notif_gated") or meta.get("pre_restore_safety")):
                    continue
                entry_paths = {_norm(p) for p in (entry.save_paths or [])}
                if discarded_set and discarded_set.intersection(entry_paths):
                    to_discard.append(entry.backup_id)
                elif promote_rest:
                    entry.cloud_metadata.pop("pre_confirmation", None)
                    if note:
                        entry.note = note
                    promoted += 1
        if promoted:
            self._save_game_index(game_id)
            self._enforce_limits(game_id)
        for bid in to_discard:
            self.delete_backup(bid)
        if promoted or to_discard:
            logger.info(
                f"Resolved pre-confirmation backups for game {game_id}: "
                f"{promoted} promoted, {len(to_discard)} discarded"
            )
        return promoted, len(to_discard)

    def promote_pre_confirmation_backups(self, game_id: str,
                                         note: str = "",
                                         include_identity_pending: bool = False,
                                         include_notif_gated: bool = False) -> int:
        """Turn every temporary (pre-confirmation) backup of *game_id* into a
        definitive one: the user just confirmed the auto-detected save paths,
        so the session backups protecting them are now regular history.

        include_identity_pending: also promote backups held for an
        unconfirmed IDENTITY, not just an unconfirmed path (see
        create_backup's own identity_alternates) — False by default,
        deliberately: an ordinary path-confirmation flow (auto-scan panel's
        Apply, Edit Game's Save) must never promote one of these on its
        own, since promoting keeps it (and its rotation-limit pressure) on
        whichever entry the identity mystery's auto-pick landed on, which
        may not even be the right one. True only at the genuine
        identity-resolution call sites (main_window's _apply_path_add_version
        / _apply_path_overwrite) — landing there IS the answer.

        include_notif_gated: same idea, for the THIRD independent reason a
        backup can be pre_confirmation — a regression/unbacked warning that
        was pending when it was written (see mark_notif_gated). A game can
        have this AND an identity mystery at once; resolving one must never
        silently promote the other's still-unanswered capture as if the
        player had confirmed it too. True only at main_window's
        "backup_now_unbacked" action handler — the one place a click
        actually says "yes, trust this content."

        *note*, when given, replaces the backups' provisional note so the UI
        stops labelling them as pending. Rotation limits are re-enforced
        afterwards; promoted backups become eligible for cloud upload on the
        next sync. Returns the number of promoted entries.
        """
        promoted = 0
        with _index_lock:
            for entry in self._index:
                if entry.game_id != game_id:
                    continue
                meta = entry.cloud_metadata or {}
                if not meta.get("pre_confirmation"):
                    continue
                if meta.get("identity_pending") and not include_identity_pending:
                    continue
                if meta.get("notif_gated") and not include_notif_gated:
                    continue
                if meta.get("pre_restore_safety"):
                    # A DIFFERENT vintage from whatever this promotion
                    # round is actually about (see mark_pre_restore_safety)
                    # — promoting it here would trust a possibly much
                    # earlier rejected state as current history, which is
                    # not what confirming THIS session's captures means.
                    continue
                entry.cloud_metadata.pop("pre_confirmation", None)
                entry.cloud_metadata.pop("identity_pending", None)
                entry.cloud_metadata.pop("identity_alternates", None)
                entry.cloud_metadata.pop("notif_gated", None)
                if note:
                    entry.note = note
                promoted += 1
        if promoted:
            self._save_game_index(game_id)
            self._enforce_limits(game_id)
            logger.info(
                f"Promoted {promoted} pre-confirmation backup(s) for game {game_id}"
            )
        return promoted

    def discard_pre_confirmation_backups(self, game_id: str,
                                         include_notif_gated: bool = False) -> int:
        """Delete every temporary (pre-confirmation) backup of *game_id* —
        the auto-detected paths they covered were rejected or suppressed,
        so per the confirmation contract their session backups go with them.
        Definitive backups are never touched. Returns the number deleted.

        Never touches an identity_pending backup (see create_backup's own
        identity_alternates) — there is no "rejected" answer for an
        unresolved identity mystery, only an eventual one of
        main_window's actual identity-resolution outcomes, and deleting
        real session saves because of it would be a straight data loss
        with no way back.

        Never touches a pre_restore_safety backup either (see
        mark_pre_restore_safety) — that one is a DIFFERENT vintage, a
        rejected state from a possibly much earlier restore, not one of
        the captures THIS discard round is actually about. Sweeping it up
        too would be the same "no way back" data loss for a completely
        unrelated moment in this game's history.

        include_notif_gated: also delete backups held for an unresolved
        regression/unbacked warning (see mark_notif_gated) — False by
        default, so an UNRELATED discard round (a rejected auto-detected
        path, for instance) can't sweep up a game's still-pending
        regression/unbacked capture just because they share a game_id.
        True only at main_window's "restore_newest"/"force_restore" action
        handler — resolving THAT specific warning by restoring past it is
        the one case where discarding its own captures is the point.
        """
        with _index_lock:
            temp_ids = [
                b.backup_id for b in self._index
                if b.game_id == game_id
                and (b.cloud_metadata or {}).get("pre_confirmation")
                and not (b.cloud_metadata or {}).get("identity_pending")
                and not (b.cloud_metadata or {}).get("pre_restore_safety")
                and (include_notif_gated
                     or not (b.cloud_metadata or {}).get("notif_gated"))
            ]
        for bid in temp_ids:
            self.delete_backup(bid)
        if temp_ids:
            logger.info(
                f"Discarded {len(temp_ids)} pre-confirmation backup(s) for game {game_id}"
            )
        return len(temp_ids)

    def anchor_destinations(self, entry: BackupEntry, game_id: str) -> bool:
        """Turn a relative destination into this machine's real one. True on change.

        An archive whose saves belong under a game — RPG Maker's ``www/save``,
        Ren'Py's ``game/saves`` — has no absolute destination to record: there
        is no answer until a game anchors it, and inventing one is the damage
        this whole area exists to avoid. So it keeps the CHAIN and a folder
        name, and waits.

        A game arriving is that anchor, and it knows far more than the archive
        does — where it is installed, which executable is its own. Once it is
        here the answer exists, and leaving the archive on its placeholder
        means the stub is carried into every backup taken afterwards.

        Only what is genuinely unanchored is touched:

          * an absolute destination already IS an answer and is left alone;
          * a registry path is not a folder at all;
          * a chain that does not resolve on this machine changes nothing.

        The chain stays either way — it is the portable half, and the half
        another machine anchors for itself.
        """
        from core.registry_saves import is_registry_path as _is_reg

        paths = list(entry.save_paths or [])
        if not paths:
            return False
        dmap = dict(self.orphan_dest_map(entry))
        changed = False
        for i, p in enumerate(paths):
            if not p or _is_reg(p):
                continue
            try:
                if Path(p).is_absolute():
                    continue
            except (OSError, ValueError):
                continue
            chain = (entry.content_chain_for(p) or entry.chain_for(p) or "").strip()
            if not chain:
                continue
            resolved = chain_destination(chain, game_id)
            if resolved is None:
                continue
            paths[i] = str(resolved)
            changed = True
            # The per-source map answers "where does THIS folder go back?" —
            # the same question, so it learns the same answer.
            for src, rec in dmap.items():
                if (rec.get("path") or "").casefold() == p.casefold():
                    dmap[src] = dict(rec, path=str(resolved))
        if not changed:
            return False
        entry.save_paths = paths
        if dmap:
            meta = dict(entry.cloud_metadata or {})
            meta[self.ORPHAN_DEST_KEY] = dmap
            entry.cloud_metadata = meta
        return True

    def adopt_backups(self, from_game_id: str, to_game_id: str,
                      to_game_name: str, to_exe_path: str = "",
                      to_folder_name: str = "",
                      only_identity_pending: bool = False) -> int:
        """Re-file every backup of *from_game_id* under *to_game_id*.

        A save folder registered by hand starts as a placeholder entry: real
        saves, but no game behind them. Whatever was backed up in the meantime
        belongs to that placeholder's id and its own storage folder — history
        stranded on a stub. When the game itself turns up, this moves those
        backups across so they become that game's own history: the zips are
        relocated into its folder, the entries re-stamped, and both per-folder
        indexes rewritten.

        Deliberately a MOVE, not a copy: two indexes claiming the same
        backup_id would resurface it as a duplicate on the next scan.

        only_identity_pending: only move backups held for an unconfirmed
        IDENTITY (see create_backup's own identity_alternates) — for the
        case of a game whose IDENTITY, not its save paths, was ambiguous
        (see main_window's _apply_path_reassign / _apply_path_new_game):
        *from_game_id* here is a real library entry that may carry its
        own long-settled backup history of its own game — and possibly
        even its OWN, unrelated unconfirmed-path backups from the other
        provisional mechanism — none of which belong to whoever the
        identity mystery resolves to. Only the session's own
        identity-pending backups do. Every moved one is also promoted
        (both flags cleared) as part of the move — landing on the
        correct entry IS the confirmation, so there is nothing left
        pending afterwards.

        Returns how many backups were re-filed.
        """
        if not from_game_id or not to_game_id or from_game_id == to_game_id:
            return 0
        with _index_lock:
            moving = [b for b in self._index if b.game_id == from_game_id
                      and (not only_identity_pending
                           or (b.cloud_metadata or {}).get("identity_pending"))]
            old_folder = self._game_folder_for_entry(moving[0]) if moving else ""
        if not moving:
            return 0

        target_folder = to_folder_name or get_install_folder_name(
            to_exe_path or "", to_game_name, to_game_id, to_folder_name or None)
        dest_dir = BACKUP_DIR / target_folder
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            logger.warning(f"Cannot prepare {dest_dir} to adopt backups: {e}")
            return 0

        moved = 0
        for entry in moving:
            src = Path(entry.zip_path)
            dest = dest_dir / src.name
            try:
                if src.exists() and src.resolve() != dest.resolve():
                    if dest.exists():
                        # Same backup_id already there — keep the existing file
                        # and drop the duplicate rather than overwrite it.
                        src.unlink(missing_ok=True)
                    else:
                        shutil.move(str(src), str(dest))
            except Exception as e:
                logger.warning(f"Could not move {src} into {dest_dir}: {e}")
                continue
            with _index_lock:
                for b in self._index:
                    if b.backup_id == entry.backup_id:
                        b.game_id = to_game_id
                        b.game_name = to_game_name or b.game_name
                        b.zip_path = str(dest)
                        # What the game knows and the archive did not. The
                        # executable is what anchors an install-relative
                        # chain, so without it on the row the destination
                        # can only be worked out again from the library.
                        if not b.exe_path and to_exe_path:
                            b.exe_path = to_exe_path
                        # A placeholder destination becomes the real one now
                        # that there is a game to measure it from — see
                        # anchor_destinations. Left alone, the stub is copied
                        # into every backup taken after this.
                        self.anchor_destinations(b, to_game_id)
                        if b.cloud_metadata and b.cloud_metadata.get("orphan"):
                            b.cloud_metadata = dict(b.cloud_metadata)
                            b.cloud_metadata.pop("orphan", None)
                        if only_identity_pending and b.cloud_metadata:
                            b.cloud_metadata = dict(b.cloud_metadata)
                            b.cloud_metadata.pop("pre_confirmation", None)
                            b.cloud_metadata.pop("identity_pending", None)
                            b.cloud_metadata.pop("identity_alternates", None)
            moved += 1

        if moved:
            self._save_game_index(to_game_id)
            # Only clean up the OLD folder when it really is a different one.
            # When the game reclaimed the placeholder's folder name the two
            # coincide, and the cleanup branch would delete the index that was
            # just written there — the backups would survive in memory and
            # vanish on the next start.
            if old_folder and old_folder != target_folder:
                self._save_game_index(from_game_id, _folder_hint=old_folder)
            logger.info(f"Adopted {moved} backup(s) from placeholder {from_game_id} "
                        f"into {to_game_name!r} ({to_game_id})")
        return moved

    def get_backups_for_game(self, game_id: str) -> list[BackupEntry]:
        with _index_lock:
            snapshot = [copy.deepcopy(b) for b in self._index if b.game_id == game_id]
        return sorted(
            snapshot,
            key=lambda b: b.created_dt,
            reverse=True,
        )

    # A restore is usually not a single one: the player walks back through the
    # list to find the right point. For this long after one, the saves on disk
    # are "whatever the last restore put there", not something to protect.
    RESTORE_QUIET_SECONDS = _RESTORE_QUIET_SECONDS

    def note_restore(self, *game_ids: str) -> None:
        """Record that a restore for these game ids has just finished.

        Read back by seconds_since_restore (the pre-restore safety copy's quiet
        window) and by the in-game backup timer, which must start a full
        interval over after a restore instead of counting from the last backup.
        More than one id because a restore can be requested under the backup's
        own game id or under the library entry it was adopted into.
        """
        import time
        now = time.time()
        for gid in game_ids:
            if gid:
                self._restore_stamps[gid] = now

    def last_restore_time(self, game_id: str) -> float:
        """Epoch seconds of the last restore finished for *game_id*, or 0."""
        return self._restore_stamps.get(game_id or "", 0.0)

    def seconds_since_restore(self, *game_ids: str) -> Optional[float]:
        """Seconds since the most recent restore among *game_ids*, or None when
        none of them has been restored in this session."""
        import time
        stamps = [self._restore_stamps[g] for g in game_ids if g in self._restore_stamps]
        if not stamps:
            return None
        return max(0.0, time.time() - max(stamps))

    def stored_backup_for_current_state(self, game_id: str,
                                        save_paths: list) -> Optional[BackupEntry]:
        """The stored backup that already holds what *save_paths* contain right
        now, or None when no backup of this game does.

        Compared by content — the same per-file SHA-256 manifest and whole-state
        hash create_backup records — so a file rewritten with identical bytes
        still counts as stored and a changed byte does not. The state is derived
        exactly the way create_backup derives it (same file filtering, same
        archive names, the user's unticked files left out), which is what makes
        the two hashes comparable at all.

        Every backup of the game takes part: the main line, the side branch
        (earlier safety copies, provisional captures) and versions added by
        hand — any of them is a copy of the saves that can be restored. One
        that is known corrupt or whose zip is gone is not a copy of anything.
        An empty answer when the state cannot be hashed (never a false match).
        """
        from core.registry_saves import is_registry_path, registry_key_exists
        try:
            fs_paths = [Path(p) for p in save_paths
                        if not is_registry_path(p) and Path(p).exists()]
            valid_reg = [p for p in save_paths
                         if is_registry_path(p) and registry_key_exists(p)]
            if not fs_paths and not valid_reg:
                return None
            usable = []
            for b in self.get_backups_for_game(game_id):
                if (b.verify_state or "") in ("corrupt", "missing"):
                    continue
                manifest = (b.cloud_metadata or {}).get("file_manifest") or {}
                if not self._manifest_is_comparable(manifest):
                    continue
                if not b.zip_path or not Path(b.zip_path).is_file():
                    continue
                usable.append((b, manifest))
            if not usable:
                return None
            files = self._collect_save_files(
                fs_paths, _declared_chain_dirs(game_id), None,
                self._excluded_files_for(game_id))
            # The newest backup's manifest as the "previous" one, so a file
            # that has not changed since is never re-read (see _build_manifest).
            manifest, _rf, _re, _changed, state = self._build_manifest(
                files, valid_reg, usable[0][1])
            if not manifest or not state:
                return None
            for b, bm in usable:
                if state == self.state_hash_of(bm):
                    return b
        except Exception as e:
            logger.debug(f"Could not compare the current saves of {game_id} with "
                         f"its backups: {e}")
        return None

    def _pre_restore_skip_reason(self, game_ids: tuple, paths: list) -> str:
        """Why the pre-restore safety copy is not needed, or "" when it is.

        Two things must BOTH hold for a copy to be taken:

        - the saves are not what a restore itself wrote a moment ago — the
          player stepping through restore points would otherwise get a copy of
          every point they just tried, each on top of the one before;
        - no stored backup already holds this exact state — a copy of a backup
          is a second file for the same bytes.
        """
        since = self.seconds_since_restore(*game_ids)
        if since is not None and since < self.RESTORE_QUIET_SECONDS:
            return (f"another restore finished {since:.0f}s ago "  # i18n-ignore (log text)
                    f"(quiet window {self.RESTORE_QUIET_SECONDS}s)")
        # The backup's own game id and, for one adopted into the library, the
        # library entry's: either may be where the matching copy is filed.
        for gid in dict.fromkeys(g for g in game_ids if g):
            stored = self.stored_backup_for_current_state(gid, paths)
            if stored is not None:
                return f"the current saves are already stored in backup {stored.backup_id}"  # i18n-ignore (log text)
        return ""

    def mark_last_restored(self, game_id: str, backup_id: str) -> None:
        """Flag *backup_id* as the state SaveSync itself most recently
        restored onto this game's save folder — landing on it again is the
        intended outcome, not a regression (see detect_regression's own
        expected_backup_id). Stored on the backup entry itself, in the same
        on-disk index every other backup fact lives in — durable across an
        app restart, unlike an in-memory dict keyed by game_id, which loses
        the answer the moment the process ends. At most one entry per game
        carries the flag; restoring again (to this same backup or another)
        moves it, never stacks it.
        """
        changed = False
        with _index_lock:
            for entry in self._index:
                if entry.game_id != game_id:
                    continue
                meta = entry.cloud_metadata or {}
                is_target = entry.backup_id == backup_id
                was_flagged = bool(meta.get("last_restored"))
                if is_target and not was_flagged:
                    entry.cloud_metadata = dict(meta)
                    entry.cloud_metadata["last_restored"] = True
                    changed = True
                elif not is_target and was_flagged:
                    entry.cloud_metadata = dict(meta)
                    entry.cloud_metadata.pop("last_restored", None)
                    changed = True
        if changed:
            self._save_game_index(game_id)

    def clear_last_restored(self, game_id: str) -> None:
        """Drop *game_id*'s last_restored flag, if any — called by
        create_backup itself once genuinely NEW, trusted progress is
        written past the restored point, so the flag doesn't outlive its
        purpose. Without this it would sit on that one old entry forever;
        harmless in practice (rotation still reclaims the entry
        eventually, and expected_backup_id only ever matters again if
        CURRENT content exactly re-matches that same old backup — a real
        but remote coincidence), but there's no reason to let a fact stay
        on record once nothing needs it to answer anything.

        No-op backup_id ("") to mark_last_restored: nothing in this
        game's history has that id, so its own "is_target" never
        matches and every currently-flagged entry (there's at most one)
        falls into the "not target, was flagged" branch and gets cleared
        — the same loop, used as a clear instead of a move.
        """
        self.mark_last_restored(game_id, "")

    def get_last_restored_backup_id(self, game_id: str) -> str:
        """The backup_id mark_last_restored last flagged for *game_id*, or
        "" when none is flagged — see detect_regression's expected_backup_id.
        """
        with _index_lock:
            for entry in self._index:
                if entry.game_id == game_id and (entry.cloud_metadata or {}).get("last_restored"):
                    return entry.backup_id
        return ""

    def newest_trusted_backup_id(self, game_id: str) -> str:
        """The newest backup for *game_id* on the main line (not a side-branch
        copy — see is_side_backup) and not known to be corrupt or missing, or
        "" if none exists.

        get_backups_for_game()[0] — "the newest backup" — is the right
        answer for detect_regression's own hash comparison (the actual,
        factual newest content, provisional or not), but the WRONG one
        anywhere a "restore last backup" / "restore newest" action picks
        its target: a pre_confirmation entry is, by construction,
        unverified content nobody has confirmed yet (the very state a
        regression/unbacked warning exists to question, or an earlier
        restore's own rejected safety copy) — restoring TO it would put
        exactly that back on disk, undoing the point of restoring at all.
        This is what every such action site should call instead.
        """
        with _index_lock:
            for entry in sorted(
                    (b for b in self._index if b.game_id == game_id),
                    key=lambda b: b.created_dt, reverse=True):
                # Neither provisional NOR a pre-restore safety copy: the latter
                # is the state a restore just moved AWAY from, so "restore the
                # newest" landing on it would undo the restore it followed. And
                # not an archive the integrity checks found broken or gone —
                # "restore the newest" pointing at one that cannot be restored
                # is no answer (it falls through to the next one).
                if (not self.is_side_backup(entry)
                        and (entry.verify_state or "") not in ("corrupt", "missing")):
                    return entry.backup_id
        return ""

    def newest_restore_target(self, game_id: str) -> str:
        """The backup to offer the player as a "restore last backup"
        target: the newest TRUSTED one (newest_trusted_backup_id) when any
        exists, else simply the newest backup of any kind. Only "" when
        this game has no backups on record at all.

        The choice a regression/unbacked warning actually asks the player
        to make is binary — restore the previous state, or keep this one
        and make it official — and that only works as a real choice when
        "restore" always has something concrete to point at. Preferring a
        provisional entry with nothing else to offer is not the silent
        default that newest_trusted_backup_id alone would produce (this
        game's newest CONFIRMED state, mistaken for verified when it
        isn't) — it's a known trade shown to the player as exactly that
        (see show_save_reverted's row text), who can just as well pick
        "back it up now" instead if they don't want it.
        """
        trusted = self.newest_trusted_backup_id(game_id)
        if trusted:
            return trusted
        backups = self.get_backups_for_game(game_id)
        return backups[0].backup_id if backups else ""

    def mark_pre_restore_safety(self, backup_id: str) -> None:
        """Tag *backup_id* as a pre-restore safety copy — filed provisional
        too when the restore asked for that (safety_provisional); either way a
        side-branch copy (see is_side_backup). A distinct, permanent marker,
        not the backup's (locale-baked, translated) note text.

        discard_pre_confirmation_backups and promote_pre_confirmation_backups
        both exclude a backup carrying this tag, the same way they already
        exclude identity_pending: it is a different VINTAGE from whatever
        notif_gated capture create_backup's OTHER pre_confirmation reason
        produces THIS restore, made by a possibly much earlier one, and
        must not be swept up by a later, unrelated restore's own discard —
        the exact data loss this whole distinction exists to prevent.
        """
        game_id = ""
        with _index_lock:
            for entry in self._index:
                if entry.backup_id != backup_id:
                    continue
                meta = dict(entry.cloud_metadata or {})
                meta["pre_restore_safety"] = True
                entry.cloud_metadata = meta
                game_id = entry.game_id
                break
        if game_id:
            self._save_game_index(game_id)

    def mark_notif_gated(self, backup_id: str) -> None:
        """Tag *backup_id* as filed provisional because a regression/
        unbacked warning was pending when it was written (see
        main_window's notif_gated / _launch_notification_pending) — a
        third, independent reason a backup can be pre_confirmation,
        alongside identity_pending and pre_restore_safety.

        Without its own tag this reason is indistinguishable from
        identity_pending in the same index: a game can genuinely have
        BOTH at once (an exe-path identity mystery racing an unrelated
        regression/unbacked finding), and promote/discard_pre_confirmation_
        backups need to act on exactly one reason at a time. Resolving the
        identity question (_apply_path_add_version / _apply_path_overwrite)
        must promote only the identity_pending capture, not ALSO silently
        promote a still-unanswered regression/unbacked one just because it
        happens to share the same game_id — that would trust unverified
        content the player never actually confirmed. Idempotent: safe to
        call again on an already-tagged entry (a dedup-skip landing on the
        same provisional backup a later tick).

        Only ever tags an entry that IS temporary. create_backup hands back
        the existing backup when it writes nothing (state unchanged, held
        back as a regression), and the callers tag whatever came back: that
        would mark a real backup as "held for review", raising a review
        badge over history nobody is questioning.
        """
        game_id = ""
        with _index_lock:
            for entry in self._index:
                if entry.backup_id != backup_id:
                    continue
                meta = entry.cloud_metadata or {}
                if not meta.get("pre_confirmation"):
                    break
                if not meta.get("notif_gated"):
                    meta = dict(meta)
                    meta["notif_gated"] = True
                    entry.cloud_metadata = meta
                    game_id = entry.game_id
                break
        if game_id:
            self._save_game_index(game_id)

    def has_identity_pending_backups(self, game_id: str) -> bool:
        """True when *game_id* still has at least one temporary backup
        held for an unresolved IDENTITY mystery (see create_backup's own
        identity_alternates) — durable across app restarts, unlike the
        live overlay's own in-memory pending state (main_window's
        _pending_path_changed), since the answer lives on the backup
        entries themselves. The card badge and every promote/discard/
        resolve guard read this rather than that in-memory dict."""
        with _index_lock:
            return any(
                b.game_id == game_id and (b.cloud_metadata or {}).get("identity_pending")
                for b in self._index
            )

    def has_notif_gated_backups(self, game_id: str) -> bool:
        """True when *game_id* has a notif_gated capture (see
        mark_notif_gated) that NOTHING has superseded yet — no TRUSTED
        (main-line, see is_side_backup) backup created since. Durable across app
        restarts and independent of whether the live overlay's own
        in-memory pending state (main_window's _pending_cloud_notification
        / _pending_regression) still remembers it — a game the player
        never relaunched to actually see the warning still reads True.

        The "superseded" half matters because "Restore"/"Back it up now"
        aren't the only ways this ever resolves — a later launch's own
        clean re-check also clears the PENDING state (main_window's
        dicts) without touching the tag on the entry itself, on purpose:
        a capture nobody confirmed must stay just as excluded from
        newest_trusted/future identity-resolution promotions as one
        still awaiting an answer (see
        promote_pre_confirmation_backups). But the CARD BADGE isn't
        making that same promise — it means "there's something here worth
        looking at", and once real, confirmed play has genuinely moved
        past that point (the same "moved on" signal clear_last_restored
        uses), there isn't, even though the old entry sits there exactly
        as unpromoted as before.
        """
        with _index_lock:
            entries = [b for b in self._index if b.game_id == game_id]
            notif_times = [
                b.created_dt for b in entries
                if (b.cloud_metadata or {}).get("notif_gated")
            ]
            if not notif_times:
                return False
            newest_notif = max(notif_times)
            return not any(
                b.created_dt > newest_notif
                and not self.is_side_backup(b)
                for b in entries
            )

    def identity_pending_info(self, game_id: str) -> tuple[str, list]:
        """(new_exe_path, [(game_id, name), …]) the most recent
        identity-pending backup for *game_id* recorded — lets a re-opened
        save-confirm panel offer the same "it's actually X" choices, and
        resolve them the same way _apply_path_reassign /
        _apply_path_new_game do, after a restart, when the live overlay's
        own in-memory alternates (and its new_exe_path) are long gone.
        ("", []) when there is nothing identity-pending to report."""
        for b in self.get_backups_for_game(game_id):   # already newest-first
            alts = (b.cloud_metadata or {}).get("identity_alternates")
            if alts:
                return b.exe_path or "", [
                    (a.get("id", ""), a.get("name", "")) for a in alts if a.get("id")
                ]
        return "", []

    def get_backups_for_folder(self, folder_name: str) -> list[BackupEntry]:
        """Return backups whose stable storage FOLDER (name-derived) matches
        *folder_name*, regardless of game_id. Belt-and-suspenders lookup for
        cross-PC backups that may still be filed under another machine's
        game_id (import_backup normally migrates these, but this covers any
        entry that hasn't been re-imported yet)."""
        if not folder_name:
            return []
        with _index_lock:
            snapshot = [copy.deepcopy(b) for b in self._index
                        if self._game_folder_for_entry(b) == folder_name]
        return sorted(snapshot, key=lambda b: b.created_dt, reverse=True)

    def get_all_backups(self) -> list[BackupEntry]:
        """Return entire index (flat). Use for batch counting — no disk I/O."""
        with _index_lock:
            return [copy.deepcopy(b) for b in self._index]

    def overview_index_snapshot(self) -> dict:
        """Cheap one-pass read for Overview charts / activity (no deepcopy).

        Returns keys:
          count — total index entries
          rows — (backup_id, game_id, created_at, size_human) tuples
          provisional_ids — game_ids with a pre_confirmation backup
          orphan_unit_count — unique orphan / no-library game_ids (donut Archivi)
          auto_ids — backup_ids made by the periodic in-game timer (see
                     is_timer_backup); a subset of rows, not removed from them
          archive_ids — game_ids that are real ARCHIVES: a save folder handed
                     over without a game (rows flagged orphan). NOT every
                     game_id missing from the library: a game that was removed
                     keeps its backups, which were made as a library game's and
                     carry no such flag.
        """
        lib_ids = self.library_game_ids()
        provisional: set[str] = set()
        orphan_gids: set[str] = set()
        archive_gids: set[str] = set()
        auto_ids: set[str] = set()
        rows: list[tuple[str, str, str, str]] = []
        with _index_lock:
            for b in self._index:
                meta = b.cloud_metadata or {}
                gid = b.game_id or ""
                if self.is_timer_backup(b):
                    auto_ids.add(b.backup_id)
                if gid and meta.get("orphan"):
                    archive_gids.add(gid)
                if meta.get("pre_confirmation") and gid:
                    provisional.add(gid)
                if gid and (bool(meta.get("orphan")) or gid not in lib_ids):
                    orphan_gids.add(gid)
                rows.append((b.backup_id, gid, b.created_at or "", b.size_human))
        return {
            "count": len(rows),
            "rows": rows,
            "provisional_ids": provisional,
            "orphan_unit_count": len(orphan_gids),
            "auto_ids": auto_ids,
            "archive_ids": archive_gids,
        }

    @staticmethod
    def is_orphan_entry(entry: BackupEntry) -> bool:
        return bool((entry.cloud_metadata or {}).get("orphan"))

    def _unique_backup_folder(self, base: str, hint: str = "") -> str:
        """``base``, or ``base~<tag>`` avoiding existing BACKUP_DIR folders.

        The tag is generic on purpose and comes from core.constants — see
        disambiguate_name for why a numeric suffix cannot be used here.
        *hint* (the source path) makes the tag stable for the same folder.
        """
        from core.constants import disambiguate_name
        if not base:
            base = "Unknown"
        taken = set()
        try:
            if BACKUP_DIR.is_dir():
                # Only folders that actually hold an archive. An empty one is
                # debris from a run that decided not to write anything, and
                # treating it as a name in use is what turned one archive
                # into "<title>", "<title>_2" and two "<title>~<tag>"s.
                taken = {p.name.casefold() for p in BACKUP_DIR.iterdir()
                         if p.is_dir() and any(p.iterdir())}
        except OSError:
            pass
        try:
            from core.library import get_library
            taken |= get_library()._resolved_folder_names()
        except Exception:
            pass
        return disambiguate_name(base, taken, hint=hint)

    def create_orphan_backup(
        self,
        game_name: str,
        save_paths: list[str],
        content_chain: str = "",
        save_chain: str = "",
        force: bool = True,
        recorded_save_paths: list[str] | None = None,
    ) -> Optional[BackupEntry]:
        """Zip save folders with a normal index, not tied to a library game.

        ``game_name`` is the folder/title hint (as with cloud indexes);
        ``save_paths`` are the zip *sources* (may be a collection copy).
        ``recorded_save_paths`` (optional) is what the index stores — the
        destination / zip-root label, never a collection parent path.
        """
        import uuid
        # Imported here rather than at module scope only because that is how
        # the one other user of it does it — but it WAS missing entirely, so
        # every call raised NameError, and the caller logs and skips, which
        # is why "Aggiungi percorso" could report folders skipped with
        # nothing to show for it.
        from core.constants import get_folder_name_for_save
        game_id = str(uuid.uuid4())
        base = get_folder_name_for_save(game_name or "", "", "")
        # The source folder is the hint, so a name that has to be
        # distinguished gets the SAME tag every time this archive is minted
        # from the same place rather than a new one on each attempt.
        sources = list(save_paths or [])
        folder = self._unique_backup_folder(base, hint=sources[0] if sources else "")
        n = len(sources)
        recorded = list(recorded_save_paths) if recorded_save_paths is not None else None
        if recorded is not None and n and len(recorded) < n:
            recorded = recorded + [recorded[-1]] * (n - len(recorded))
        cc = [content_chain or ""] * n if n else None
        sc = [save_chain or ""] * n if n else None
        # Source → destination, written down at the one moment both are known
        # for certain. `folder` is NOT a candidate for either: it is the
        # backup directory's name, already stripped of version noise, and it
        # names no location on disk.
        dest_map = {
            src: {"path": (recorded[i] if recorded and i < len(recorded)
                           else str(src)),
                  "chain": save_chain or "",
                  "content": content_chain or ""}
            for i, src in enumerate(sources)
        }
        return self.create_backup(
            game_id=game_id,
            game_name=game_name or base or "Unknown",
            save_paths=sources,
            computed_folder_name=folder,
            force=force,
            content_chains_override=cc,
            save_chains_override=sc,
            orphan=True,
            recorded_save_paths=recorded,
            orphan_dest_map=dest_map,
        )

    # ── Archive auto-backup ─────────────────────────────────────────────
    # An archive is a save folder the user handed over WITHOUT adding the
    # game to the library. It still deserves the scheduled backups a library
    # game gets, so the settings ride on the entry itself rather than on a
    # library record that does not exist.
    AUTO_ENABLED_KEY = "auto_backup_enabled"
    AUTO_INTERVAL_KEY = "auto_backup_interval_minutes"
    AUTO_LAST_KEY = "auto_backup_last"
    AUTO_ERROR_KEY = "auto_backup_last_error"
    # Minutes, not days: the folder behind an archive is a live save folder,
    # and the point of watching one is catching a session's worth of play.
    # Rotation is NOT ours — create_backup calls _enforce_limits, so an
    # archive is pruned by the same max_local_backups / retention_days /
    # min_kept_backups the rest of the app uses.
    AUTO_DEFAULT_MINUTES = 30

    # Where an archive's saves live, and which of those places to read.
    # "The index says something the provider has not been told." Written on
    # every index change, cleared by a sync that has been. It is what lets a
    # sweep have a reason to go for a game whose SAVES have not moved — a
    # note edited, a rename, an archive told about another folder — which
    # the content hash it decides on could never give it.
    INDEX_PUBLISH_KEY = "index_needs_publish"
    ORPHAN_SOURCES_KEY = "orphan_source_paths"
    ORPHAN_SKIPPED_KEY = "orphan_sources_skipped"
    # source path (casefolded) -> {"path", "chain", "content"}: where THAT
    # folder's saves belong when they are put back. Separate from the source
    # on purpose — an archive is a copy of a destination as often as it is
    # the destination itself, and the two are not required to match.
    ORPHAN_DEST_KEY = "orphan_dest_map"
    # "The index says something new about this archive that the provider has
    # not been told." Set whenever the metadata is edited, cleared when a
    # sync publishes it. Without it a sweep decides what to sync from the
    # CONTENT hash alone — so an archive told about a new folder, with not
    # one byte changed, was skipped by every sweep and the provider kept the
    # old list until somebody synced that one archive by hand.
    ORPHAN_PUBLISH_KEY = "index_needs_publish"    # back-compat alias

    @staticmethod
    def _excluded_files_for(game_id: str) -> dict:
        """``{save path: {relative name}}`` the user unticked for this game.

        Read from the same store the file lists in Add/Edit Game and in an
        archive's "Your user paths" write, so what those panels show and
        what the zip holds are one answer.
        """
        try:
            from core.config_manager import get_config
            raw = (get_config().get("auto_scan_excluded_files", {}) or {}
                   ).get(game_id) or {}
        except Exception:
            return {}
        out: dict = {}
        for save_path, rels in raw.items():
            names = {str(r).replace("\\", "/").casefold() for r in (rels or []) if r}
            if names:
                out[str(save_path).casefold()] = names
        return out

    def archive_roots(self, entry: BackupEntry) -> list:
        """One record per folder this archive holds, in the zip's own order.

        ``root`` is the zip's top-level name — the source folder's real
        name, version noise and all — with ``source`` the folder it was read
        from, ``interior`` the chain inside it and ``exists`` whether that
        source is on this machine right now.

        The ZIP is the authority on what can be restored: a root it does not
        contain cannot be, however much the index says about it, and a root
        the index knows nothing about still can. Anything unmatched simply
        comes back with an empty source.
        """
        out: list = []
        try:
            from core.registry_saves import arc_name_is_registry
        except Exception:
            def arc_name_is_registry(_a):
                return False
        try:
            with zipfile.ZipFile(entry.zip_path) as zf:
                names = zf.namelist()
        except Exception:
            logger.debug("archive_roots: %s unreadable", entry.zip_path,
                         exc_info=True)
            return out
        interiors = self._orphan_interiors(entry)
        by_root = {}
        for src in self.orphan_source_paths(entry):
            name = Path(src).name
            if name:
                by_root.setdefault(name.casefold(), src)
        seen: set = set()
        for arc in names:
            if arc.endswith("/") or arc_name_is_registry(arc):
                continue
            parts = _chain_parts(arc)
            if len(parts) < 2:
                continue                  # a bare file has no folder to pick
            root = parts[0]
            key = root.casefold()
            if key in seen:
                continue
            seen.add(key)
            src = by_root.get(key, "")
            out.append({
                "root": root,
                "source": src,
                "interior": interiors.get(key, ""),
                "exists": bool(src) and Path(src).is_dir(),
            })
        return out

    def newest_archive_row(self, rows: list) -> Optional[BackupEntry]:
        """The newest of *rows* that describes the ARCHIVE itself.

        A backup filed under an archive's game_id is not necessarily a
        backup OF the archive: a restore writes a pre-restore safety copy of
        the destination under the same id, and that row has no sources, no
        destination map and no chains. Treating it as the archive's current
        state is how one restore could leave an archive with no trace of
        where it came from or where it goes back.
        """
        best = None
        for b in rows or []:
            if self.ORPHAN_SOURCES_KEY not in (b.cloud_metadata or {}):
                continue
            if self.is_manual_version(b):
                continue        # a version added by hand: its own folder, not the archive's
            if best is None or b.created_dt > best.created_dt:
                best = b
        return best

    def orphan_sources_view(self, game_id: str) -> tuple[list[str], list[str]]:
        """``(recorded, switched off)`` for an archive, straight off the index.

        No deep copy. This is asked once per archive while the Backups page
        builds its list, and an entry carries a file manifest.
        """
        with _index_lock:
            rows = [(b.created_dt, b.cloud_metadata or {})
                    for b in self._index
                    if b.game_id == game_id and not self.is_manual_version(b)]

        def _lst(meta, key):
            raw = meta.get(key)
            return [str(x) for x in raw if str(x)] if isinstance(raw, list) else []

        # Newest row that actually SAYS something about the archive, not
        # newest row full stop. A restore files a pre-restore safety copy
        # under the same game_id, and that copy is a snapshot of a
        # destination — it carries no sources, and reading it as the current
        # state wiped every folder the archive was made from. One restore
        # and the archive had no trace of where it came from.
        for _when, meta in sorted(rows, key=lambda r: r[0], reverse=True):
            if self.ORPHAN_SOURCES_KEY in meta:
                return (_lst(meta, self.ORPHAN_SOURCES_KEY),
                        _lst(meta, self.ORPHAN_SKIPPED_KEY))
        return [], []

    def orphan_source_paths(self, entry: BackupEntry) -> list[str]:
        """Every folder an orphan archive is made FROM, newest entry wins.

        A list, and not by accident. One game keeps its saves in more than
        one place — ``game/save`` beside the install and
        ``Roaming/<game>`` in the profile are two paths of the SAME game —
        so an archive is a collection of them rather than a single folder.
        A drive that is not mounted simply contributes nothing this time
        round; mount it, or add it again, and it is back in the next
        backup.

        Empty for archives made before this was recorded, and for anything
        that is not an orphan — the caller decides what to do about that
        rather than being handed a plausible-looking wrong path.
        """
        raw = (entry.cloud_metadata or {}).get(self.ORPHAN_SOURCES_KEY)
        return [str(x) for x in raw if str(x)] if isinstance(raw, list) else []

    def orphan_sources_skipped(self, entry: BackupEntry) -> list[str]:
        """Recorded folders the user has switched OFF for this archive.

        Kept on the archive rather than dropped, because "not this time" and
        "this was never mine" are different answers and only the second one
        should lose the path.
        """
        raw = (entry.cloud_metadata or {}).get(self.ORPHAN_SKIPPED_KEY)
        return [str(x) for x in raw if str(x)] if isinstance(raw, list) else []

    def orphan_sources_to_read(self, entry: BackupEntry) -> list[str]:
        """The folders a backup of this archive would actually walk."""
        skipped = {p.casefold() for p in self.orphan_sources_skipped(entry)}
        return [p for p in self.orphan_source_paths(entry)
                if p.casefold() not in skipped]

    def orphan_dest_map(self, entry: BackupEntry) -> dict:
        """``{source (casefolded): {"path", "chain", "content"}}``, or {}.

        The restore destination recorded for each of an archive's source
        folders. Empty for archives taken before this was written, and for
        anything that is not an orphan — see _orphan_targets, which falls
        back to reading the destinations positionally in that case.
        """
        raw = (entry.cloud_metadata or {}).get(self.ORPHAN_DEST_KEY)
        if not isinstance(raw, dict):
            return {}
        out: dict = {}
        for src, rec in raw.items():
            if not src or not isinstance(rec, dict):
                continue
            out[str(src).casefold()] = {
                "path": str(rec.get("path") or ""),
                "chain": str(rec.get("chain") or ""),
                "content": str(rec.get("content") or ""),
            }
        return out

    def _orphan_interiors(self, entry: BackupEntry) -> dict:
        """``{zip root (casefolded): the chain INSIDE it}`` for an archive.

        The root is the source folder's own name — which is what the zip is
        rooted on — and never the archive's title: the title names the
        backup folder, has had its version noise stripped, and describes no
        location on any disk.

        Empty for anything with no sources on file. A root nothing is known
        about simply gets no interior, and the caller falls back to matching
        on the root alone, which is still enough to stop a folder nesting
        inside itself.
        """
        srcs = self.orphan_source_paths(entry)
        if not srcs:
            return {}
        try:
            _, _, contents = self._orphan_targets(entry, srcs)
        except Exception:
            logger.debug("orphan interiors unavailable for %s",
                         entry.backup_id, exc_info=True)
            return {}
        out: dict = {}
        for src, inner in zip(srcs, contents):
            root = Path(src).name
            if root:
                out[root.casefold()] = inner or ""
        return out

    def _archive_interiors(self, entry: BackupEntry, names) -> dict:
        """``{zip root (casefolded): the chain INSIDE it}`` for any archive.

        The recorded answer first (_orphan_interiors), then the chains the
        entry carries beside its save paths, then what the archive itself shows
        (infer_arc_interior). A copy brought from another PC has often lost the
        first two — its recorded sources point at folders that are not here —
        and a restore that does not know the structure inside a root can only
        drop the whole tree where it is told, which is how ``www/save`` ended
        up inside the ``save`` folder it belongs to.
        """
        out = dict(self._orphan_interiors(entry))
        for sp, chain in zip(entry.save_paths or [], entry.content_chains or []):
            root = Path(sp).name
            if root and chain and not out.get(root.casefold()):
                out[root.casefold()] = chain
        roots = {_chain_parts(n)[0] for n in names if len(_chain_parts(n)) > 1}
        for root in roots:
            if not out.get(root.casefold()):
                inferred = infer_arc_interior(names, root)
                if inferred:
                    out[root.casefold()] = inferred
        return out

    def _orphan_targets(self, entry: BackupEntry,
                        sources: list[str]) -> tuple[list, list, list]:
        """``(destinations, save_chains, content_chains)`` parallel to *sources*.

        The map is consulted first, because it answers per source and cannot
        be knocked out of step by a folder that was not readable this time.
        An archive written before the map existed is read positionally
        against the sources it recorded — the same pairing that produced its
        index — and only then, for a source nothing knows about, is the
        destination derived from the folder itself.

        A destination is never invented from the archive's TITLE: the title
        names the backup folder, has had its version/release noise stripped,
        and describes no location on any disk.
        """
        dmap = self.orphan_dest_map(entry)
        recorded_sources = self.orphan_source_paths(entry)
        by_pos: dict = {}
        if not dmap and recorded_sources:
            # Pre-map archive: save_paths / chains were written against the
            # sources readable at the time, in order.
            dests = list(entry.save_paths or [])
            scs = list(entry.save_chains or [])
            ccs = list(entry.content_chains or [])
            for i, src in enumerate(recorded_sources):
                if i >= len(dests):
                    break
                by_pos[src.casefold()] = {
                    "path": dests[i],
                    "chain": scs[i] if i < len(scs) else "",
                    "content": ccs[i] if i < len(ccs) else "",
                }
        out_d: list = []
        out_s: list = []
        out_c: list = []
        for src in sources:
            rec = dmap.get(str(src).casefold()) or by_pos.get(str(src).casefold())
            if rec is None:
                # Nothing on file for this folder. Read the destination off
                # the folder itself rather than off the archive's name.
                chain = ""
                try:
                    from core.manual_paths import live_save_chain, orphan_index_save_path
                    chain = live_save_chain(src) or ""
                    dest = orphan_index_save_path(src, chain, entry.game_name or "")
                except Exception:
                    dest = str(src)
                rec = {"path": dest or str(src), "chain": chain, "content": chain}
            out_d.append(rec.get("path") or str(src))
            out_s.append(rec.get("chain") or "")
            out_c.append(rec.get("content") or "")
        return out_d, out_s, out_c

    # Meaningful only to THIS machine's own detect_regression / promote /
    # discard bookkeeping — never something another machine should read as
    # a fact about a shared backup. A pre_confirmation entry never reaches
    # here (filtered out before upload, and cleared by the time promotion
    # makes one upload-eligible) — EXCEPT last_restored, which lands
    # directly on an ALREADY-trusted, possibly already-uploaded entry
    # (mark_last_restored, from restoring to something old). sync/base.py's
    # own "republish what THIS machine changed about a backup" step
    # (4b) exists precisely to push an already-uploaded entry's LATER
    # metadata edits back up — without stripping this first, restoring to
    # an old backup on one machine would publish "this state is expected"
    # to every other machine sharing this game, silently excusing a
    # genuine regression on a machine that never restored anything.
    _LOCAL_ONLY_METADATA_KEYS = (
        "last_restored", "notif_gated", "pre_restore_safety",
        "identity_pending", "identity_alternates", "pre_confirmation",
    )

    def strip_local_only_metadata(self, meta: dict | None) -> dict:
        """A copy of *meta* with every key from _LOCAL_ONLY_METADATA_KEYS
        removed. Used on BOTH sides of a transfer to another machine —
        publishable_dict strips it going OUT, and sync/base.py's download
        path (and the P2P receive path) strip it again coming IN — so an
        entry that somehow got published with one of these anyway (an
        older build that predates this stripping, or any path that
        bypassed publishable_dict) doesn't get imported and mistaken for
        a fact about the machine reading it back. Stripping is symmetric
        on purpose: the guarantee shouldn't depend on trusting what's
        already sitting on a remote or in an incoming transfer.
        """
        cleaned = dict(meta or {})
        for key in self._LOCAL_ONLY_METADATA_KEYS:
            cleaned.pop(key, None)
        return cleaned

    def publishable_dict(self, entry: BackupEntry) -> dict:
        """*entry* as it should appear in a remote index — never the
        bookkeeping that's local to THIS machine (see
        _LOCAL_ONLY_METADATA_KEYS), including the publish-tracking flag
        itself, which would otherwise differ from the copy up there the
        moment it is cleared, making every sync republish forever.
        """
        d = entry.to_dict()
        meta = self.strip_local_only_metadata(d.get("cloud_metadata"))
        meta.pop(self.INDEX_PUBLISH_KEY, None)
        d["cloud_metadata"] = meta
        return d

    def index_needs_publish(self, entry: BackupEntry) -> bool:
        """Whether this entry has an index change nobody has sent up."""
        return bool((entry.cloud_metadata or {}).get(self.INDEX_PUBLISH_KEY))

    # The archives were where this started; the question is the same for a
    # library game, and so is the answer.
    orphan_needs_publish = index_needs_publish

    def game_needs_publish(self, game_id: str) -> bool:
        """Whether any of this game's entries is waiting to be published."""
        with _index_lock:
            return any(self.index_needs_publish(b) for b in self._index
                       if b.game_id == game_id)

    def clear_index_publish_flag(self, game_id: str) -> bool:
        """The provider now has what the index says. True if anything changed."""
        touched = False
        with _index_lock:
            for b in self._index:
                if b.game_id != game_id:
                    continue
                meta = dict(b.cloud_metadata or {})
                if meta.pop(self.INDEX_PUBLISH_KEY, None) is None:
                    continue
                b.cloud_metadata = meta
                touched = True
        if touched:
            # NOT marking: this write is the record that we published.
            self._save_game_index(game_id, mark_unpublished=False)
        return touched

    clear_orphan_publish_flag = clear_index_publish_flag

    def _write_orphan_meta(self, game_id: str, key: str,
                           values: list[str]) -> bool:
        """Put *values* under *key* on every entry of an archive.

        Every entry, so the answer survives the newest backup being pruned
        by retention.
        """
        clean = [str(p) for p in (values or []) if p]
        touched = False
        with _index_lock:
            for b in self._index:
                if b.game_id != game_id or self.is_manual_version(b):
                    continue        # a version added by hand carries its own, not the archive's
                meta = dict(b.cloud_metadata or {})
                if clean:
                    if meta.get(key) == clean:
                        continue
                    meta[key] = clean
                else:
                    if key not in meta:
                        continue
                    meta.pop(key)
                # Something the index says about this archive changed, so
                # the copy on the provider is now behind. A sweep reads this
                # to decide it has a reason to go, which the content hash
                # alone would never give it.
                meta[self.INDEX_PUBLISH_KEY] = True
                b.cloud_metadata = meta
                touched = True
        if touched:
            self._save_game_index(game_id)
        return touched

    def _write_orphan_dest_map(self, game_id: str, dest_map: dict) -> bool:
        """Merge ``{source: {"path", "chain", "content"}}`` onto an archive.

        Merged, never replaced: a folder named again says where THAT folder
        belongs and has no opinion about the others.
        """
        clean: dict = {}
        for src, rec in (dest_map or {}).items():
            if not src or not isinstance(rec, dict):
                continue
            clean[str(src).casefold()] = {
                "path": str(rec.get("path") or ""),
                "chain": str(rec.get("chain") or ""),
                "content": str(rec.get("content") or ""),
            }
        if not clean:
            return False
        touched = False
        with _index_lock:
            for b in self._index:
                if b.game_id != game_id or self.is_manual_version(b):
                    continue
                meta = dict(b.cloud_metadata or {})
                current = meta.get(self.ORPHAN_DEST_KEY)
                merged = dict(current) if isinstance(current, dict) else {}
                merged.update(clean)
                if merged == current:
                    continue
                meta[self.ORPHAN_DEST_KEY] = merged
                meta[self.INDEX_PUBLISH_KEY] = True
                b.cloud_metadata = meta
                touched = True
        if touched:
            self._save_game_index(game_id)
        return touched

    def add_orphan_sources(self, game_id: str, sources: list[str],
                           dest_map: dict | None = None) -> bool:
        """Record another place this archive's saves live. True if written.

        Adds; never replaces. A folder re-added, or picked by hand on the
        Backups page, is the user naming ONE of this archive's locations —
        not correcting the others out of existence. An archive taken before
        origins were recorded carries none at all, and everything that needs
        one is then stuck: the scheduled check has nothing to read and its
        option sits greyed out with no way from the interface to supply one.
        This is that way.

        *dest_map* carries where those folders put their files BACK, which is
        a different question from where they are read from and is not
        answerable from the archive's name — see ORPHAN_DEST_KEY.
        """
        clean = [str(p) for p in (sources or []) if p]
        if not clean:
            return self._write_orphan_dest_map(game_id, dest_map or {})
        with _index_lock:
            existing = next((self.orphan_source_paths(b) for b in self._index
                             if b.game_id == game_id and not self.is_manual_version(b)), [])
        merged = list(existing)
        seen = {p.casefold() for p in merged}
        for p in clean:
            if p.casefold() in seen:
                continue
            seen.add(p.casefold())
            merged.append(p)
        wrote_map = self._write_orphan_dest_map(game_id, dest_map or {})
        if merged == existing:
            return wrote_map
        logger.info("Archive %s now reads %d folder(s)", game_id, len(merged))
        return self._write_orphan_meta(
            game_id, self.ORPHAN_SOURCES_KEY, merged) or wrote_map

    def forget_orphan_source(self, game_id: str, path: str) -> bool:
        """Drop a folder from an archive entirely — it was never its saves."""
        target = (path or "").casefold()
        if not target:
            return False
        wrote = False
        for b in list(self._index):
            if b.game_id != game_id or self.is_manual_version(b):
                continue
            wrote = self._write_orphan_meta(
                game_id, self.ORPHAN_SOURCES_KEY,
                [p for p in self.orphan_source_paths(b)
                 if p.casefold() != target]) or wrote
            wrote = self._write_orphan_meta(
                game_id, self.ORPHAN_SKIPPED_KEY,
                [p for p in self.orphan_sources_skipped(b)
                 if p.casefold() != target]) or wrote
            break
        return wrote

    def set_orphan_source_skipped(self, game_id: str, path: str,
                                  skipped: bool) -> bool:
        """Switch one of an archive's folders off, or back on."""
        target = (path or "").casefold()
        if not target:
            return False
        for b in self._index:
            if b.game_id != game_id or self.is_manual_version(b):
                continue
            current = self.orphan_sources_skipped(b)
            rest = [p for p in current if p.casefold() != target]
            return self._write_orphan_meta(
                game_id, self.ORPHAN_SKIPPED_KEY,
                (rest + [path]) if skipped else rest)
        return False

    def set_archive_auto_backup(self, game_id: str, enabled: bool,
                                interval_minutes: int = 0) -> bool:
        """Turn scheduled re-backup on/off for an archive. False if unknown.

        Written onto every entry of the archive so the setting survives the
        newest backup being pruned by retention.
        """
        interval = max(1, int(interval_minutes or self.AUTO_DEFAULT_MINUTES))
        touched = False
        with _index_lock:
            for b in self._index:
                if b.game_id != game_id:
                    continue
                meta = dict(b.cloud_metadata or {})
                meta[self.AUTO_ENABLED_KEY] = bool(enabled)
                meta[self.AUTO_INTERVAL_KEY] = interval
                b.cloud_metadata = meta
                touched = True
        if touched:
            self._save_game_index(game_id)
        return touched

    def has_local_entries(self, game_id: str) -> bool:
        """Whether this game_id has any backup in the LOCAL index.

        A cloud-only listing is shown from the remote index and has nothing
        here to write to, so anything offering to change it needs to know.
        """
        with _index_lock:
            return any(b.game_id == game_id for b in self._index)

    def archive_auto_backup(self, game_id: str) -> tuple[bool, int]:
        """``(enabled, interval_minutes)`` for an archive.

        Read straight off the index rather than through
        get_backups_for_game, which deep-copies every matching entry — and
        an entry carries a file manifest. This is asked once per archive
        while the Backups page is being built, and a collection runs to
        hundreds of them; copying all of that to read two keys is the kind
        of cost that only shows up on the machine that has the most saves.
        """
        with _index_lock:
            metas = [(b.created_dt, b.cloud_metadata or {})
                     for b in self._index if b.game_id == game_id]
        for _when, meta in sorted(metas, key=lambda x: x[0], reverse=True):
            if self.AUTO_ENABLED_KEY in meta:
                return (bool(meta.get(self.AUTO_ENABLED_KEY)),
                        int(meta.get(self.AUTO_INTERVAL_KEY)
                            or self.AUTO_DEFAULT_MINUTES))
        return (False, self.AUTO_DEFAULT_MINUTES)

    def _mark_archive_checked(self, game_id: str, error: str = "") -> None:
        from datetime import datetime, timezone
        stamp = datetime.now(timezone.utc).isoformat()
        with _index_lock:
            for b in self._index:
                if b.game_id != game_id:
                    continue
                meta = dict(b.cloud_metadata or {})
                meta[self.AUTO_LAST_KEY] = stamp
                if error:
                    meta[self.AUTO_ERROR_KEY] = error[:200]
                else:
                    meta.pop(self.AUTO_ERROR_KEY, None)
                b.cloud_metadata = meta
        self._save_game_index(game_id, mark_unpublished=False)

    def _archive_is_due(self, game_id: str, interval_minutes: int) -> bool:
        from datetime import datetime, timezone, timedelta
        # Raw index read, not get_backups_for_game — same reasoning as
        # archive_auto_backup's own docstring: that one deep-copies every
        # matching entry, manifest included, and this runs on the same
        # once-a-minute poll.
        with _index_lock:
            metas = [b.cloud_metadata or {} for b in self._index
                     if b.game_id == game_id]
        last = ""
        for meta in metas:
            last = max(last, str(meta.get(self.AUTO_LAST_KEY) or ""))
        if not last:
            return True                       # never checked: due now
        try:
            when = datetime.fromisoformat(last)
        except ValueError:
            return True
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - when
                >= timedelta(minutes=interval_minutes))

    def rebackup_archive(self, game_id: str, sources: list[str] | None = None,
                         recorded: list[str] | None = None,
                         force: bool = False,
                         check_unbacked: bool = False,
                         report_regression: bool = False
                         ) -> tuple[bool, str] | tuple[bool, str, object]:
        """Back the archive's source folders up again, INTO THE SAME archive.

        ``(created, detail)`` — or ``(created, detail, regressed_to)`` when
        *report_regression* is True (create_backup's own return shape,
        passed straight through; *regressed_to* is None, a BackupEntry, or
        the string "unbacked", exactly as there).

        force / check_unbacked / report_regression: create_backup's own
        parameters, threaded straight through — an archive has no game
        session to be "inside" or "outside" of, so every re-backup of one
        is the "outside the game" case by default, but only main_window's
        single/Backup-Tutti archive job actually opts into check_unbacked
        (reviewable hold-back) and force (a reviewer's own "keep it
        anyway"). The periodic archive scheduler (_on_archive_tick) and
        the other, narrower callers (a manual-path re-verify, sync's own
        "is there anything local to publish" check) leave both False,
        unchanged from before these parameters existed — there is no
        modal-safe way for a background timer to ask the question, the
        same reasoning notif_gated exists for on the library-game side,
        just with no equivalent machinery built for archives (yet) to
        hold the answer between now and the next time a person is looking.

        The existing game_id and backup folder are
        reused on purpose: minting a new pair — which is what
        create_orphan_backup does — would leave a separate archive per run,
        so retention would never prune any of them and the Backups page
        would grow an entry a week for one folder.

        *sources* overrides the folders recorded on the archive, for when the
        same saves turn up somewhere ELSE — a drive back under a different
        letter, a folder moved. Without it this would read the recorded path,
        find it gone, and report "source unavailable" while the saves sat
        readable at the new one: the archive would be neither updated nor
        duplicated, and nothing would have been captured. The new location is
        written onto the backup this call creates, so the next run finds it
        without being told again. *recorded* likewise replaces the restore
        destination stored on the index.
        """
        existing = self.get_backups_for_game(game_id)
        if not existing:
            return False, "archive not found"
        # The newest row that describes the ARCHIVE, falling back to the
        # newest row at all — an archive made before sources were recorded
        # has none, and it still has a name and a folder.
        newest = (self.newest_archive_row(existing)
                  or max(existing, key=lambda b: b.created_dt))
        # A place this archive's saves live, learned on the way past: a
        # folder re-added, or one picked by hand. Recorded BEFORE anything
        # else is decided, because doing it further down — on the backup
        # this call creates — loses it in every case where no backup is
        # created, and a folder moved but not played in since is byte-for-
        # byte what was archived, so the answer is "unchanged" and the
        # archive would go on naming only paths that are not there.
        if sources:
            _new = [str(p) for p in sources if p]
            # A relocation names the same saves in a new place, so the
            # destination the archive already carries is the one that
            # follows them there — the new folder is a source, and nothing
            # about it says where its files belong.
            _old_src = self.orphan_source_paths(newest)
            if _old_src:
                _td, _ts, _tc = self._orphan_targets(newest, _old_src[:1])
                _inherit = [_td[0]] * len(_new)
                _isc = [_ts[0]] * len(_new)
                _icc = [_tc[0]] * len(_new)
            else:
                _inherit, _isc, _icc = self._orphan_targets(newest, _new)
            if recorded:
                _r = [str(x) for x in recorded if x]
                if _r:
                    while len(_r) < len(_new):
                        _r.append(_r[-1])
                    _inherit = _r[:len(_new)]
            self.add_orphan_sources(game_id, _new, dest_map={
                src: {"path": d, "chain": sc, "content": cc}
                for src, d, sc, cc in zip(_new, _inherit, _isc, _icc)
            })
            newest = (self.newest_archive_row(
                self.get_backups_for_game(game_id)) or newest)

        # The SOURCES — the folders the zip is read FROM. Deliberately not
        # written back over the destinations below: *recorded* is the
        # caller's override for where the saves BELONG, and assigning the
        # sources to that name is what silently turned every re-backup of a
        # collection archive into "the archive restores to the shelf it was
        # copied from" — one call, and the destination was gone for good.
        src_paths = self.orphan_source_paths(newest)
        if not src_paths:
            return False, "no source recorded"

        # Only the folders the user left switched on, and only the ones that
        # are here. One game keeps its saves in more than one place and an
        # external drive is not always mounted; a backup of what IS readable
        # is the right answer, and the missing half rejoins the next one.
        alive = [p for p in self.orphan_sources_to_read(newest)
                 if Path(p).exists()]
        if not alive:
            return False, "source unavailable"

        # Where each of those folders puts its files back, looked up per
        # source so a drive that is off its cable this time cannot shift the
        # rest along by one. An explicit override from the caller wins.
        dests, save_chains, content_chains = self._orphan_targets(newest, alive)
        if recorded:
            _rec = [str(p) for p in recorded if p]
            if _rec:
                while len(_rec) < len(alive):
                    _rec.append(_rec[-1])
                dests = _rec[:len(alive)]

        # return_status, not "did it hand back an entry": create_backup
        # returns the EXISTING entry when the folder has not changed, so a
        # truthy result says nothing about whether anything was written.
        # force defaults False same as always ("unchanged folder: no new
        # zip") — only a reviewer's own "keep it anyway" (main_window's
        # RegressionReviewDialog._on_keep) ever passes True, to push a
        # held-back result through on purpose.
        entry, created, regressed_to = self.create_backup(
            game_id=game_id,
            game_name=newest.game_name,
            save_paths=alive,
            computed_folder_name=self._game_folder_for_entry(newest),
            force=force,
            orphan=True,
            recorded_save_paths=list(dests) or None,
            content_chains_override=list(content_chains),
            save_chains_override=list(save_chains),
            orphan_dest_map={
                src: {"path": d, "chain": sc, "content": cc}
                for src, d, sc, cc in zip(alive, dests, save_chains,
                                          content_chains)
            },
            check_unbacked=check_unbacked,
            report_regression=True,
            return_status=True,
        )
        if entry is None:
            result = (False, "backup failed")
        elif not created:
            result = (False, "regression" if regressed_to is not None else "unchanged")
        else:
            result = (True, entry.backup_id)
        return (*result, regressed_to) if report_regression else result

    def archive_display_name(self, game_id: str) -> str:
        """What to call an archive on screen. Empty when it is not one."""
        with _index_lock:
            names = [(b.created_dt, b.game_name or "") for b in self._index
                     if b.game_id == game_id]
        return max(names, key=lambda r: r[0])[1] if names else ""

    def backupable_archive_ids(self) -> list[str]:
        """Archives with somewhere to read, for "back up everything".

        An archive is a save folder the user handed over WITHOUT adding the
        game to the library, so it appears in no library listing — which is
        exactly how "back up everything" managed to mean "everything in the
        library" and quietly pass over folders the user is still playing out
        of. It is the same everything.

        Only ones with a folder switched on and actually present: the rest
        have nothing to read and would add a line to the batch that could
        only report failure.
        """
        try:
            from core.config_manager import get_config
            if not get_config().get("backup_archives_too", True):
                return []
        except Exception:
            pass
        lib_ids = self.library_game_ids()
        out: list[str] = []
        seen: set = set()
        for b in self.get_orphan_backups():
            gid = b.game_id
            if not gid or gid in seen or gid in lib_ids:
                continue
            seen.add(gid)
            if any(Path(p).exists() for p in self.orphan_sources_to_read(b)):
                out.append(gid)
        return out

    def _orphan_game_ids(self) -> set[str]:
        """Distinct game_ids of archive/orphan backups — no deepcopy, no
        file manifests read, unlike get_orphan_backups() (built for
        callers that need the full entries, and does copy.deepcopy() per
        one via get_all_backups()). Just the ids is all a due-for-backup
        poll running once a minute (see archives_due_for_backup) can
        afford to ask for.
        """
        lib_ids = self.library_game_ids()
        with _index_lock:
            return {
                b.game_id for b in self._index
                if b.game_id and (self.is_orphan_entry(b) or b.game_id not in lib_ids)
            }

    def archives_due_for_backup(self) -> list[str]:
        """game_ids of archives whose scheduled re-backup is due.

        Runs on a 60s timer (main_window's _on_archive_tick, sized to the
        shortest interval an archive can be given — set_archive_auto_backup
        clamps to a 1-minute floor, so the poll has to be at least that
        fine to not overshoot it), which is exactly why this whole method
        and _archive_is_due read the raw index directly instead of the
        deep-copying accessors used elsewhere: a poll meant to answer
        "is anything due" cheaply should not itself be the expensive part,
        however many archives or however much backup history there is.
        """
        due: list[str] = []
        for gid in self._orphan_game_ids():
            enabled, interval = self.archive_auto_backup(gid)
            if enabled and self._archive_is_due(gid, interval):
                due.append(gid)
        return due

    def library_game_ids(self) -> set[str]:
        try:
            from core.library import get_library
            return get_library().all_game_ids()
        except Exception:
            return set()

    def get_orphan_backups(self) -> list[BackupEntry]:
        """Backups marked orphan, or whose game_id is not in the library."""
        lib_ids = self.library_game_ids()
        out = []
        for b in self.get_all_backups():
            if self.is_orphan_entry(b) or (b.game_id and b.game_id not in lib_ids):
                out.append(b)
        return out

    def orphan_folders(self) -> dict[str, int]:
        """folder_name → backup count for archives with no library game."""
        counts: dict[str, int] = {}
        for b in self.get_orphan_backups():
            folder = self._game_folder_for_entry(b)
            if not folder:
                continue
            counts[folder] = counts.get(folder, 0) + 1
        return counts

    # ── Archives that share a library game's name ───────────────────────────

    _LEGACY_FOLDER_RE = None

    def name_collision(self, title: str, hint: str = "") -> Optional[dict]:
        """What an archive titled *title* would land on: the backup folder it
        would be filed under is already in use. None when that name is free.

        ``{"folder", "holders", "key"}`` — the folder name, everything stored
        under that name (see name_holders — there can be several: a library
        game and the archive kept separate from it last time) and what an
        answer about it is stored under. Decided by the function that files
        the archive (_unique_backup_folder), so it is asked exactly when the
        archive would otherwise be given a tag — never on a name that merely
        resembles one, such as a game's earlier name. Whether the two are one
        game is not something a shared name can say."""
        from core.constants import get_folder_name_for_save
        base = get_folder_name_for_save(title or "", "", "")
        if not base or self._unique_backup_folder(base, hint=hint) == base:
            return None
        holders = self.name_holders(base)
        game = next((h["game"] for h in holders if h["game"] is not None), None)
        return {"folder": base, "holders": holders,
                "key": game.id if game else f"folder:{base}"}

    def name_holders(self, base: str) -> list:
        """Every entry stored under the backup folder name *base*: the library
        games and the archives whose folder is *base* or a tagged form of it
        (``base~4f2a91``, or an old ``base_2``).

        One dict each — ``id`` (the game_id), ``kind`` ("game" / "archive"),
        ``name``, ``folder``, ``where`` (its save folder, or the folder an
        archive reads), ``last`` (when its last backup of its own history was
        made, "" when there is none), ``count`` and ``game`` (the library
        entry, None for an archive). *last* is what tells two games of one
        name apart, so it is the last time the game was played and backed up:
        a version added by hand is dated when it was added, and a safety copy
        when a restore ran, and neither is that."""
        from core.constants import get_install_folder_name, strip_disambiguation_tag
        want = (base or "").casefold()
        with _index_lock:
            by_gid: dict = {}
            for b in self._index:
                by_gid.setdefault(b.game_id, []).append(
                    (b.created_dt, b.created_at, self.is_side_backup(b),
                     self._game_folder_for_entry(b), b.game_name or "",
                     self.is_orphan_entry(b)))

        def _last(rows) -> str:
            own = [r for r in rows if not r[2]] or rows
            return max(own, key=lambda r: r[0])[1] if own else ""

        out: list = []
        lib_ids: set = set()
        try:
            from core.library import get_library
            games = get_library().all_games()
        except Exception:
            games = []
        for g in games:
            folder = get_install_folder_name(
                g.exe_path or "", g.name, g.id, g.computed_folder_name)
            if not folder or strip_disambiguation_tag(folder).casefold() != want:
                continue
            lib_ids.add(g.id)
            rows = by_gid.get(g.id, [])
            out.append({"id": g.id, "kind": "game", "name": g.name, "folder": folder,
                        "where": next((p for p in (g.save_paths or []) if p), ""),
                        "last": _last(rows), "count": len(rows), "game": g})
        for gid, rows in by_gid.items():
            if gid in lib_ids or not any(r[5] for r in rows):
                continue
            folder = max(rows, key=lambda r: r[0])[3]
            if strip_disambiguation_tag(folder).casefold() != want:
                continue
            newest = max(rows, key=lambda r: r[0])
            entries = self.get_backups_for_game(gid)
            row = self.newest_archive_row(entries) or (entries[0] if entries else None)
            where = ""
            if row is not None:
                where = next((p for p in self.orphan_source_paths(row) if p), "") \
                    or next((p for p in (row.save_paths or []) if p), "")
            out.append({"id": gid, "kind": "archive", "name": newest[4] or folder,
                        "folder": folder, "where": where,
                        "last": _last(rows), "count": len(rows), "game": None})
        games_first = [h for h in out if h["kind"] == "game"]
        archives = sorted((h for h in out if h["kind"] != "game"),
                          key=lambda h: h["last"], reverse=True)
        return games_first + archives

    def _files_of(self, folder: str, game_id: str, cache: dict | None):
        """The files a backup of *folder* would hold under *game_id*'s rules —
        walked once per folder and rule set when a *cache* is passed. The same
        dropped folder comes up for every entry stored under a name, and once
        more for when it was last written; a game install walked five times on
        the GUI thread is a window that stops answering."""
        chain_dirs = _declared_chain_dirs(game_id)
        excluded = self._excluded_files_for(game_id)
        key = (str(folder), chain_dirs, repr(sorted((k, sorted(v)) for k, v in excluded.items())))
        if cache is not None and key in cache:
            return cache[key]
        files = self._collect_save_files([Path(folder)], chain_dirs, None, excluded)
        if cache is not None:
            cache[key] = files
        return files

    def holding_backup(self, pairs, cache: dict | None = None) -> Optional[BackupEntry]:
        """The backup, in any of the histories asked about, whose files are,
        byte for byte, the ones in a folder — None when there is none.

        *pairs* is ``[(folder, game_id), …]``: each folder is compared with
        that game's or archive's backups. Compared by CONTENT HASH, as a
        backup's own dedup is: a name says nothing about whether two folders
        hold the same saves, and neither does a version number. The files are
        the ones a backup of the folder would hold (same collection rules, same
        unticked files), and only their contents are compared, not the names
        they sit under — the zip's root is the folder's own name, which differs
        between one drop and the next, so a state hash that includes it would
        never match.

        Sizes first: they cost a stat each, and only a history holding the
        same sizes is worth reading the files for. A folder that comes up
        against several histories is read once — the hashes of the first pass
        are the next one's starting point."""
        built: dict = {}                 # folder -> the manifest built for it
        for folder, game_id in pairs:
            p = Path(folder or "")
            if not folder or not p.is_dir():
                continue
            held = [(b, (b.cloud_metadata or {}).get("file_manifest") or {})
                    for b in self.get_backups_for_game(game_id)]
            held = [(b, m) for b, m in held if m and self._manifest_is_comparable(m)]
            if not held:
                continue
            all_files = self._files_of(folder, game_id, cache)
            if not all_files:
                continue

            def _size(fp: str) -> int:
                try:
                    return int(str(fp).split("|", 1)[0])
                except ValueError:
                    return -1

            sizes = []
            for f, _root in all_files:
                try:
                    sizes.append(f.stat().st_size)
                except OSError:
                    sizes = None            # unreadable now: no claim either way
                    break
            if sizes is None:
                continue
            sizes.sort()
            candidates = [(b, m) for b, m in held
                          if sorted(_size(v) for v in m.values()) == sizes]
            if not candidates:
                continue
            manifest = self._build_manifest(all_files, [], built.get(folder, {}))[0]
            built[folder] = manifest
            want = sorted(self._fp_content(v) for v in manifest.values())
            for b, m in candidates:
                if sorted(self._fp_content(v) for v in m.values()) == want:
                    return b
        return None

    def backup_holding_folder(self, folder: str, game_id: str) -> Optional[BackupEntry]:
        """holding_backup for one folder and one history."""
        return self.holding_backup([(folder, game_id)])

    def saves_last_changed(self, folder: str, game_id: str = "", cache: dict | None = None) -> float:
        """When the newest file a backup of *folder* would hold was last
        written (a timestamp), 0.0 when there is none — the other half of "is
        this the game I played last week": the last backup of each entry
        stored under the name, and when these saves last changed."""
        p = Path(folder or "")
        if not folder or not p.is_dir():
            return 0.0
        newest = 0.0
        for f, _root in self._files_of(folder, game_id, cache):
            try:
                newest = max(newest, f.stat().st_mtime)
            except OSError:
                pass
        return newest

    @staticmethod
    def matching_save_path(game, folder: str) -> str:
        """The save folder of library game *game* that *folder* is another copy
        of — the one with the same NAME, since a backup's zip is rooted on the
        folder's name and restore finds its destination by it. "" when none
        has that name: such a folder cannot be laid out like the game's own
        backups, and is not offered as one of its versions."""
        from core.registry_saves import is_registry_path
        want = Path(folder or "").name.casefold()
        if not want:
            return ""
        for sp in (game.save_paths or []):
            if sp and not is_registry_path(sp) and Path(sp).name.casefold() == want:
                return sp
        return ""

    @staticmethod
    def version_source(game, path: str) -> str:
        """Where, inside *path*, the saves are that go with library game
        *game* — "" when nowhere is laid out like one of the game's own save
        folders.

        *path* is what was handed over: the save folder itself, or a whole
        game folder (another version of the game, say) with the saves inside.
        Looked for by the shape of the game's own save folders, not by
        anything read from the handed-over folder's name or from a chain
        detected on it — a whole game folder has none:

          * the folder itself, when it is named like one of them;
          * the same tail — ``game/saves``, ``www/save`` — inside it;
          * a folder of that name, when exactly one sits within a few levels
            (two of them would be a guess).
        """
        from core.registry_saves import is_registry_path
        root = Path(path or "")
        if not path or not root.is_dir():
            return ""
        targets = [Path(sp) for sp in (game.save_paths or [])
                   if sp and not is_registry_path(sp)]
        for sp in targets:
            if sp.name and root.name.casefold() == sp.name.casefold():
                return str(root)
        for sp in targets:
            tail = list(sp.parts[1:]) if sp.anchor else list(sp.parts)
            for n in (3, 2):
                if len(tail) >= n:
                    inner = root.joinpath(*tail[-n:])
                    if inner.is_dir():
                        return str(inner)
        for sp in targets:
            if not sp.name:
                continue
            found = set()
            for depth in range(1, 4):
                pattern = "/".join(["*"] * (depth - 1) + [sp.name])
                try:
                    found.update(str(p) for p in root.glob(pattern) if p.is_dir())
                except OSError:
                    pass
            if len(found) == 1:
                return found.pop()
        return ""

    def add_version_to_archive(self, archive_id: str, folder: str, note: str = "") -> Optional[BackupEntry]:
        """Store *folder* as another version of archive *archive_id*: ONE zip of
        that folder alone, filed under the archive and kept beside its history.

        Not "another folder the archive reads from" — that is what re-adding a
        moved folder does, and from then on every scheduled backup of the
        archive would zip both folders into one snapshot. This is a single
        copy of what was handed over: it names its own folder, describes
        nothing about the archive (newest_archive_row and the source lists
        pass it over), and is restored to where the archive's own saves go —
        the destination and chains are the archive's, inherited the way a
        moved folder inherits them."""
        rows = self.get_backups_for_game(archive_id)
        newest = self.newest_archive_row(rows) or (rows[0] if rows else None)
        if newest is None or not folder or not Path(folder).is_dir():
            return None
        known = self.orphan_source_paths(newest)
        dests, save_chains, content_chains = self._orphan_targets(
            newest, known[:1] or [str(folder)])
        dest, sc, cc = dests[0], save_chains[0], content_chains[0]
        entry, created = self.create_backup(
            game_id=archive_id,
            game_name=newest.game_name,
            save_paths=[str(folder)],
            note=note,
            computed_folder_name=self._game_folder_for_entry(newest),
            force=True,
            skip_mtime_preflight=True,
            orphan=True,
            recorded_save_paths=[dest],
            content_chains_override=[cc],
            save_chains_override=[sc],
            orphan_dest_map={str(folder): {"path": dest, "chain": sc, "content": cc}},
            return_status=True,
            extra_metadata={self.MANUAL_VERSION_KEY: True},
        )
        return entry if created else None

    def add_version_to_game(self, game, folder: str, note: str = "") -> Optional[BackupEntry]:
        """Store *folder* as another version of library game *game*.

        Written as an ordinary backup of the game — its destination is the
        game's own save folder, its chains come from the game — so restoring
        it by hand puts the files where the game's own backups do. It is
        filed in the side branch (MANUAL_VERSION_KEY), not the main line: it
        may be older than the game's newest, and must not become what the
        game's live saves are compared against or what "restore the newest"
        picks. None when there is no save folder of that name to lay it out
        by, or nothing could be written.

        Never skipped as "already current": a folder of older saves has older
        mtimes, and with the same number of files a preflight would say so."""
        target = self.matching_save_path(game, folder)
        if not target:
            return None
        entry, created = self.create_backup(
            game_id=game.id,
            game_name=game.name,
            save_paths=[str(folder)],
            exe_path=game.exe_path or "",
            note=note,
            computed_folder_name=game.computed_folder_name or None,
            force=True,
            skip_mtime_preflight=True,
            recorded_save_paths=[target],
            return_status=True,
            extra_metadata={self.MANUAL_VERSION_KEY: True},
        )
        return entry if created else None

    def remove_empty_legacy_folders(self) -> int:
        """Delete the numbered folders ("Foo_2", from before names were tagged)
        that hold nothing at all — debris from the run that numbered them, with
        no backup, index or remote copy behind it. Only an EMPTY folder, and
        only one whose plain twin ("Foo") exists; anything with an archive in
        it is left exactly as it is."""
        import re
        if BackupManager._LEGACY_FOLDER_RE is None:
            BackupManager._LEGACY_FOLDER_RE = re.compile(r"^(?P<base>.+)_\d+$")
        removed = 0
        try:
            dirs = [p for p in BACKUP_DIR.iterdir() if p.is_dir()]
        except OSError:
            return 0
        for d in dirs:
            m = BackupManager._LEGACY_FOLDER_RE.match(d.name)
            if not m or not (BACKUP_DIR / m.group("base")).is_dir():
                continue
            try:
                if any(d.iterdir()):
                    continue
                d.rmdir()
                removed += 1
            except OSError:
                pass
        return removed

    # ── Answers about them ──

    @staticmethod
    def archive_choice(key: str, source: str) -> str:
        """What was decided about folder *source* under *key* — "skip" (don't
        ask again), or "" when nothing was. Nothing else is remembered: an
        answer to add it to something, or to keep it apart, is about THESE
        saves, and the same folder may hold other ones — or another game —
        the next time. (Older configs may carry "separate" / "keep_both"; they
        are read as no answer.) Paths compare without regard to case."""
        per = ((get_config().get("archive_choices", {}) or {}).get(key, {}) or {})
        want = (source or "").casefold()
        for path, choice in per.items():
            if path.casefold() == want and choice == "skip":
                return "skip"
        return ""

    @staticmethod
    def set_archive_choice(key: str, source: str, choice: str) -> None:
        cfg = get_config()
        choices = {k: dict(v) for k, v in (cfg.get("archive_choices", {}) or {}).items()}
        per = choices.setdefault(key, {})
        for path in [p for p in per if p.casefold() == (source or "").casefold()]:
            del per[path]
        per[source] = choice
        cfg.set("archive_choices", choices)

    @staticmethod
    def clear_archive_choices(key: str) -> None:
        """Forget every answer under *key*: the question comes back."""
        cfg = get_config()
        choices = {k: dict(v) for k, v in (cfg.get("archive_choices", {}) or {}).items()}
        if choices.pop(key, None) is not None:
            cfg.set("archive_choices", choices)

    @staticmethod
    def skipped_archives() -> dict:
        """{key: [source, ...]} of what was answered "skip" — the part of the
        answers Settings shows (a "keep both" leaves an archive to see)."""
        out: dict = {}
        for key, per in (get_config().get("archive_choices", {}) or {}).items():
            sk = [s for s, c in per.items() if c == "skip"]
            if sk:
                out[key] = sk
        return out

    def find_orphan_backups_for_game(self, game) -> list[BackupEntry]:
        """Orphan index entries whose name/folder matches *game*."""
        if game is None:
            return []
        from core.constants import (
            version_insensitive_slug,
            get_install_folder_name,
            get_folder_name_for_save,
        )

        names = set()
        for n in (
            getattr(game, "name", "") or "",
            *(getattr(game, "name_history", None) or []),
            *(getattr(game, "name_hints", None) or []),
        ):
            n = (n or "").strip()
            if n:
                names.add(n.casefold())
                names.add(version_insensitive_slug(n))

        folders = set()
        try:
            fn = get_install_folder_name(
                getattr(game, "exe_path", "") or "",
                getattr(game, "name", "") or "",
                getattr(game, "id", "") or "",
                getattr(game, "computed_folder_name", None),
            )
            if fn:
                folders.add(fn.casefold())
                folders.add(version_insensitive_slug(fn))
            for hn in (getattr(game, "name_history", None) or []):
                f = get_folder_name_for_save(
                    hn, getattr(game, "exe_path", "") or "",
                    getattr(game, "id", "") or "")
                if f:
                    folders.add(f.casefold())
                    folders.add(version_insensitive_slug(f))
            for fh in (getattr(game, "folder_history", None) or []):
                if fh:
                    folders.add(str(fh).casefold())
                    folders.add(version_insensitive_slug(str(fh)))
        except Exception:
            pass

        if not names and not folders:
            return []

        matched: list[BackupEntry] = []
        seen_ids: set[str] = set()
        for b in self.get_orphan_backups():
            if b.backup_id in seen_ids:
                continue
            gname = (b.game_name or "").strip()
            folder = self._game_folder_for_entry(b)
            hit = False
            if gname:
                if gname.casefold() in names or version_insensitive_slug(gname) in names:
                    hit = True
            if not hit and folder:
                if folder.casefold() in folders or version_insensitive_slug(folder) in folders:
                    hit = True
            if hit:
                seen_ids.add(b.backup_id)
                matched.append(b)
        return sorted(matched, key=lambda b: b.created_dt, reverse=True)

    def orphan_units(self) -> list[dict]:
        """One dict per orphan archive (unique game_id), newest backup wins.

        Fields: game_id, game_name, save_paths, folder, save_hash, synced_to,
        needs_sync (True when not yet uploaded to any provider).
        """
        rows: dict[str, list] = {}
        for b in self.get_orphan_backups():
            if b.game_id:
                rows.setdefault(b.game_id, []).append(b)
        # The newest row that IS the archive. A pre-restore safety copy is
        # filed under the same game_id and is newer than everything else the
        # moment it is written; read as the unit, an archive would be synced
        # from the destination it had just been restored to.
        by_id: dict[str, BackupEntry] = {}
        for gid, group in rows.items():
            pick = (self.newest_archive_row(group)
                    or max(group, key=lambda b: b.created_dt))
            by_id[gid] = pick
        units = []
        for gid, b in by_id.items():
            meta = b.cloud_metadata or {}
            synced_to = list(meta.get("synced_to") or [])
            units.append({
                "game_id": gid,
                "game_name": b.game_name or self._game_folder_for_entry(b) or "Unknown",
                "save_paths": list(b.save_paths or []),
                "folder": self._game_folder_for_entry(b),
                "save_hash": meta.get("save_hash") or "",
                "synced_to": synced_to,
                "last_synced_hash": meta.get("last_synced_hash") or "",
                "needs_sync": not bool(synced_to) or bool(
                    meta.get(self.INDEX_PUBLISH_KEY)
                ) or (
                    bool(meta.get("save_hash"))
                    and meta.get("save_hash") != meta.get("last_synced_hash")
                ),
            })
        return units

    def orphan_sync_jobs(self) -> list[dict]:
        """Sync-queue jobs for orphan archives that still need a cloud upload.

        Empty when the user has taken archives out of "everything" — the
        same setting that keeps them out of Backup Tutti, because a sweep
        that backs them up and does not send them up is half an answer.
        A button pressed on one archive is not a sweep and ignores this.
        """
        try:
            from core.config_manager import get_config
            if not get_config().get("backup_archives_too", True):
                return []
        except Exception:
            pass
        jobs = []
        for u in self.orphan_units():
            if not u.get("needs_sync"):
                continue
            if not u.get("save_paths"):
                continue
            jobs.append({
                "game_id": u["game_id"],
                "game_name": u["game_name"],
                "save_paths": list(u["save_paths"]),
                "exe_path": "",
                "computed_folder_name": u.get("folder") or "",
                "name_history": [],
                "orphan": True,
            })
        return jobs

    def orphan_sync_job(self, game_id: str) -> dict | None:
        """The sync job for ONE archive, asked for by name. None if unknown.

        orphan_sync_jobs() answers "what still needs uploading" for a sweep,
        so it skips anything that looks up to date. This answers "this one,
        now": a button pressed on an archive is not a question about whether
        it looked due.
        """
        for u in self.orphan_units():
            if u.get("game_id") != game_id or not u.get("save_paths"):
                continue
            return {
                "game_id": u["game_id"],
                "game_name": u["game_name"],
                "save_paths": list(u["save_paths"]),
                "exe_path": "",
                "computed_folder_name": u.get("folder") or "",
                "name_history": [],
                "orphan": True,
            }
        return None

    def mark_orphan_synced(self, game_id: str, provider_ids: list[str] | None = None,
                           save_hash: str = "", persist: bool = True) -> None:
        """Stamp orphan backups after a successful cloud upload (no library row).

        *persist*=False updates the in-memory index only — Sync Tutti uses that
        to avoid rewriting index.json on the GUI thread for every archive.
        """
        if not game_id:
            return
        providers = [p for p in (provider_ids or []) if p]
        with _index_lock:
            touched = False
            for b in self._index:
                if b.game_id != game_id:
                    continue
                meta = dict(b.cloud_metadata or {})
                meta["orphan"] = True
                synced = list(meta.get("synced_to") or [])
                for pid in providers:
                    if pid not in synced:
                        synced.append(pid)
                if synced:
                    meta["synced_to"] = synced
                h = save_hash or meta.get("save_hash") or ""
                if h:
                    meta["last_synced_hash"] = h
                    meta["save_hash"] = meta.get("save_hash") or h
                meta["orphan_sync_status"] = "synced" if synced else "local_only"
                b.cloud_metadata = meta
                touched = True
        if touched and persist:
            try:
                self._save_game_index(game_id, mark_unpublished=False)
            except Exception:
                logger.debug("mark_orphan_synced save failed", exc_info=True)

    def flush_orphan_indexes(self, game_ids: list[str] | None = None) -> None:
        """Write index.json for orphan game_ids (after a deferred batch stamp).

        mark_unpublished=False, because this IS the bookkeeping that records
        publication — Sync Tutti defers the "synced" stamp to the end of the
        batch and this is where it lands. With the default the write set
        INDEX_PUBLISH_KEY again on every archive that had just been synced,
        immediately after sync_backups had cleared it: needs_sync came back
        True for all of them, so the NEXT sweep re-uploaded and republished
        the entire collection, and the one after that, for ever. Nothing was
        ever skipped and every Sync Tutti did the same full round of work.
        """
        ids = list(game_ids or [])
        if not ids:
            return
        seen = set()
        for gid in ids:
            if not gid or gid in seen:
                continue
            seen.add(gid)
            try:
                self._save_game_index(gid, mark_unpublished=False)
            except Exception:
                logger.debug("flush_orphan_indexes failed for %s", gid, exc_info=True)

    def get_backup(self, backup_id: str) -> Optional[BackupEntry]:
        with _index_lock:
            entry = next((b for b in self._index if b.backup_id == backup_id), None)
            return copy.deepcopy(entry) if entry else None

    # ── Save-state regression ────────────────────────────────────────────────

    # How far a write can land BEFORE the moment SaveSync started tracking a
    # process and still count as that process's own — not general "recent
    # write" amnesty, specifically attribution to a tracked PID. The process
    # itself is detected by polling (core.monitor), not an OS launch hook, so
    # "tracking started" can trail the process's real start by a poll cycle
    # or more (longer still if the monitor was in its backed-off idle
    # interval before a nudge() woke it); a write the game made in that gap
    # is exactly as much "the game's own" as one made a second after tracking
    # began. Widened from a bare clock-rounding margin (was 2.0s, just
    # covering create_time()'s 0.1s cache rounding) to actually cover that
    # detection lag.
    _PID_TRACKING_LAG_S = 15.0

    def current_state_hash(self, game_id: str, save_paths: list,
                           changes_explained_since: float = 0) -> str:
        """The state hash of a game's saves AS THEY ARE NOW.

        Comparable with the hash recorded on its backups because it goes
        through the same derivation. The newest backup's manifest is passed in
        as the previous one so unchanged files are never re-read — that is
        what keeps this in the milliseconds and lets it run at game launch
        instead of needing a watcher.

        *changes_explained_since*: a changed file written at or after this
        timestamp does not count against the returned hash — and neither does
        a NEW file (one the newest backup never had) written at or after it —
        it still counts as changed everywhere else (create_backup's own manifest pass is
        untouched by this; a real backup must reflect real bytes). This
        exists for the two callers that use this hash to decide whether to
        warn the player that something looks wrong (detect_regression, and
        the cloud "download instead?" prompt): a save folder is not only
        touched by the player. RPG Maker rewrites its own settings file
        (volume, window size) the moment it opens, before any of THIS
        session's saving has happened — a write byte-for-byte as real as any
        other, but one the game itself just made, not something that
        happened while nothing was running to see it. Pass the tracked
        process's own create_time here when there is one (see
        ProcessMonitor.tracked_process_start_time) rather than an arbitrary
        "how recent counts" window: a write is explained by THIS session the
        moment it lands at or after that process actually started, whether
        that's one second later or five minutes into a slow-loading game,
        and never explained by a coincidence of timing otherwise. Zero (the
        default) keeps this exactly the strict, literal comparison it always
        was — nothing calls it leniently by accident.
        """
        from core.registry_saves import is_registry_path, registry_key_exists
        try:
            fs_paths = [Path(p) for p in save_paths
                        if not is_registry_path(p) and Path(p).exists()]
            valid_reg = [p for p in save_paths
                         if is_registry_path(p) and registry_key_exists(p)]
            if not fs_paths and not valid_reg:
                return ""
            backups = [b for b in self.get_backups_for_game(game_id)
                       if not self.is_manual_version(b)]
            prev = ((backups[0].cloud_metadata or {}).get("file_manifest", {})
                    if backups else {})
            files = self._collect_save_files(fs_paths, _declared_chain_dirs(game_id))
            manifest, _rf, _re, changed, state = self._build_manifest(
                files, valid_reg, prev)
            # Diagnostic only, and cheap: changed is already computed by
            # _build_manifest for its own "did anything change" answer, this
            # just surfaces WHICH files it was — the one thing missing when
            # a state-hash mismatch (regression check, cloud-download prompt)
            # needs explaining after the fact ("saves were the exact same").
            if changed and prev:
                logger.debug(
                    f"current_state_hash({game_id}): {len(changed)} file(s) "
                    f"differ from the last backup's manifest: {changed[:10]}"
                    f"{'…' if len(changed) > 10 else ''}"
                )
            if changed and prev and changes_explained_since > 0:
                cutoff = changes_explained_since - self._PID_TRACKING_LAG_S
                lenient = None
                explained = []
                from core.registry_saves import (arc_name_is_registry,
                                                 registry_arc_name,
                                                 registry_last_write)
                _reg_by_arc = {registry_arc_name(rp): rp for rp in valid_reg}
                for arc in changed:
                    fp = manifest.get(arc, "")
                    parts = fp.split("|")
                    # 3 parts: a real file, not a "[deleted] ..." marker (a
                    # deletion has no fresh write to explain it — still counts).
                    if len(parts) != 3:
                        continue
                    # A file the backup never had is only explained when it is
                    # a FILE this session created: a registry key appearing
                    # means a save path was added, which no process start
                    # accounts for.
                    if arc not in prev and arc_name_is_registry(arc):
                        continue
                    if arc_name_is_registry(arc):
                        # A registry export's fingerprint is "len|reg|sha": it
                        # carries no time, so float() failed and a key the game
                        # rewrites on every start (Unity's PlayerPrefs: window
                        # position, monitor, session count) was never explained
                        # - each launch read as "changed outside SaveSync". The
                        # key's own last-write time is its modification time.
                        _rp = _reg_by_arc.get(arc)
                        mtime = float(registry_last_write(_rp) or 0.0) if _rp else 0.0
                        if mtime <= 0:
                            continue
                    else:
                        try:
                            mtime = float(parts[1])
                        except ValueError:
                            continue
                    if mtime >= cutoff:
                        if lenient is None:
                            lenient = dict(manifest)
                        if arc in prev:
                            lenient[arc] = prev[arc]   # counts as unchanged here
                        else:
                            # Created by this session — a game's first autosave
                            # or a persistent file that did not exist at the
                            # last backup. Not in the backup, so it counts as
                            # not being in the state either; leaving it in
                            # made a game that wrote one new file in its first
                            # second read as "unbacked".
                            lenient.pop(arc, None)
                        explained.append(arc)
                if lenient is not None:
                    lenient_state = self.state_hash_of(lenient)
                    logger.debug(
                        f"current_state_hash({game_id}): {len(explained)} of "
                        f"{len(changed)} changed file(s) written at/after "
                        f"{cutoff:.1f} (this session's own) — not counted: "
                        f"{explained[:10]}{'…' if len(explained) > 10 else ''}"
                    )
                    state = lenient_state
            return state if manifest else ""
        except Exception as e:
            logger.debug(f"Could not hash current save state for {game_id}: {e}")
            return ""

    def archive_already_on_disk(self, row: "BackupEntry", dest_paths: list) -> bool:
        """True when this machine already holds everything archive *row* would restore, byte for byte: every file of its manifest is present
        under *dest_paths* (where a restore would put them) with the same content hash.

        It answers "is there anything to download?" - NOT "is this the same game?": a backup is matched to a game by its name (see
        find_orphan_backups_for_game) and the player is the one asked. An archive that also recorded a place that is never a save location (a Wine
        runtime's /dev/shm, from before that was excluded) is judged by the rest: nothing there is worth restoring. False whenever the comparison
        cannot be made (no content hashes, a registry key, nothing on disk yet): the offer stands."""
        try:
            manifest = (row.cloud_metadata or {}).get("file_manifest") or {}
            if not manifest or not self._manifest_is_comparable(manifest):
                return False
            from core.registry_saves import is_registry_path
            from core.save_detector import is_never_save_location
            recorded_never = any(is_never_save_location(p) for p in (row.save_paths or []) if p and not is_registry_path(p))
            existing = [Path(p) for p in dest_paths
                        if p and not is_registry_path(p) and not is_never_save_location(p) and Path(p).exists()]
            if not existing:
                return False
            files = self._collect_save_files(existing, frozenset())
            local, _rf, _re, _changed, _state = self._build_manifest(files, [], {})
            if not local:
                return False
            for arc, fp in manifest.items():
                mine = local.get(arc)
                if mine is None:
                    if recorded_never:
                        continue                      # (it came from that place)
                    return False
                if self._fp_content(mine) != self._fp_content(fp):
                    return False
            return True
        except Exception:
            logger.debug("Could not compare an archive with the disk", exc_info=True)
            return False

    @staticmethod
    def _manifest_is_comparable(manifest: dict) -> bool:
        """True when every fingerprint carries a content hash.

        A manifest written before per-file content hashing holds only
        ``size|mtime``, so its state hash depends on the file NAMES alone —
        two completely different states with the same file list would hash
        identically. Comparing against one of those could report a regression
        that never happened, so they are left out entirely.
        """
        if not manifest:
            return False
        return all(len(str(fp).split("|")) == 3 and str(fp).split("|")[2]
                   for fp in manifest.values())

    def detect_regression(self, game_id: str, save_paths: list,
                          expected_backup_id: str = "",
                          changes_explained_since: float = 0
                          ) -> tuple[Optional[BackupEntry], bool]:
        """Compare the current save state against this game's backup history.

        Returns ``(regressed_to, is_unbacked)``:

        - *regressed_to*: an OLDER backup the current state exactly
          matches, or None. Playing a game produces save content that has
          never existed before, so landing exactly on an OLD backup's
          state cannot be the result of play — something put an earlier
          state back (a launcher's cloud sync, a manual copy, an external
          tool).
        - *is_unbacked*: True when the current state matches NEITHER the
          newest backup NOR any older one — content this game's backup
          history has never seen at all (played without SaveSync running,
          on another PC, or changed by something outside it entirely).
          Always False when *regressed_to* is set — the two readings are
          mutually exclusive outcomes of the same one comparison.

        *expected_backup_id* is the backup SaveSync itself last restored
        for this game: landing exactly on that state is the intended
        outcome — neither a regression nor "unbacked" (it is exactly
        backed, by the restore that just happened).

        *changes_explained_since*: forwarded to current_state_hash as-is,
        no fallback applied here — pass 0 for a strict, literal comparison
        (the right choice with no process to attribute a write to: a
        library-wide sweep, or a restore that ran with the game closed),
        or a tracked process's start time so a write the game made on its
        own opening doesn't read as either a regression or unbacked
        content (see _PID_TRACKING_LAG_S).

        Only backups whose manifest is comparable take part; see
        _manifest_is_comparable for why.
        """
        usable = [b for b in self.get_backups_for_game(game_id)
                  if self._manifest_is_comparable(
                      (b.cloud_metadata or {}).get("file_manifest") or {})]
        if not usable:
            return None, False     # nothing to compare against at all

        current = self.current_state_hash(
            game_id, save_paths,
            changes_explained_since=changes_explained_since)
        if not current:
            return None, False

        # get_backups_for_game returns newest first — by date, which for a
        # version added by hand is when it was added. The live saves are
        # measured against the head of the game's own history instead; the
        # added versions still count as states the saves may match.
        newest = next((b for b in usable if not self.is_manual_version(b)), usable[0])
        if current == self.state_hash_of(
                (newest.cloud_metadata or {}).get("file_manifest") or {}):
            return None, False     # up to date with the latest backup

        for older in usable:
            if older is newest:
                continue
            if not current == self.state_hash_of(
                    (older.cloud_metadata or {}).get("file_manifest") or {}):
                continue
            if older.backup_id == expected_backup_id:
                # Exactly the intended outcome of a restore SaveSync itself
                # just did — matches something known, so this returns here
                # rather than falling through to "matches nothing".
                return None, False
            logger.warning(
                f"Save state for {game_id} matches an older backup "
                f"({older.backup_id}, {older.created_at}) — something put "
                f"an earlier state back")
            return older, False

        # Matches neither the newest backup nor any older one: content
        # this game's history has never seen.
        logger.info(
            f"Save state for {game_id} matches no known backup — "
            f"never backed up, or changed outside SaveSync")
        return None, True

    # ── Integrity ────────────────────────────────────────────────────────────

    def _repair_legacy_metadata(self, backup_id: str) -> bool:
        """Rebuild manifest/save_hash/mtime metadata for a backup made before
        per-file manifests existed.

        Walks the zip once: every member's size, mtime (from the zip's stored
        timestamps, fallback: the archive's own mtime) and sha256 become a
        fingerprint — the exact ``size|mtime|sha256`` format the current code
        produces — and ``saves_entry_count`` / ``saves_max_mtime`` are derived
        from it. Without this, such a backup is invisible to the mtime preflight
        and content-hash dedup: Backup Tutti would re-create the game every
        time even though nothing changed (the reported legacy-game symptom).
        """
        import zipfile

        entry = self.get_backup(backup_id)
        if entry is None:
            return False
        zp = Path(entry.zip_path)
        if not zp.exists() or not zipfile.is_zipfile(zp):
            return False
        manifest: dict[str, str] = {}
        from core.zip_guard import check_archive, hash_member
        try:
            with zipfile.ZipFile(zp) as zf:
                check_archive(zf)                 # (a zip bomb is refused - see core.zip_guard)
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    size = info.file_size
                    try:
                        dt = info.date_time
                        mtime = datetime(*dt).timestamp()
                    except (ValueError, TypeError, OverflowError):
                        mtime = 0.0
                    h = hash_member(zf, info)
                    manifest[info.filename] = f"{size}|{mtime:.6f}|{h}"
        except (zipfile.BadZipFile, OSError, KeyError) as e:
            logger.warning(f"Legacy repair could not read {backup_id}: {e}")
            return False
        if not manifest:
            return False
        state_hash = self.state_hash_of(manifest)
        max_mtime = self._manifest_max_mtime(manifest)
        with _index_lock:
            for b in self._index:
                if b.backup_id == backup_id:
                    meta = dict(b.cloud_metadata or {})
                    meta["file_manifest"] = manifest
                    meta["save_hash"] = state_hash
                    meta["saves_entry_count"] = len(manifest)
                    meta["saves_max_mtime"] = max_mtime
                    b.cloud_metadata = meta
                    break
        logger.info(
            f"Legacy backup {backup_id} repaired: {len(manifest)} files, "
            f"save_hash {state_hash[:12]}"
        )
        return True

    def repair_legacy_backups(self) -> tuple[int, int]:
        """Scan every indexed backup and repair legacy entries (those lacking
        per-file manifests / save hashes). Returns ``(repaired, failures)``.

        Runs on a worker thread during startup self-checks: it re-reads every
        legacy zip once, which is the only way to derive the metadata, and
        writes the repaired index per game. Backups that are already current
        are left untouched, so steady-state runs are free.
        """
        with _index_lock:
            candidates = [
                b.backup_id for b in self._index
                if not ((b.cloud_metadata or {}).get("file_manifest")
                        and (b.cloud_metadata or {}).get("save_hash"))
            ]
        repaired = 0
        failures = 0
        dirty: set[str] = set()
        for bid in candidates:
            try:
                if self._repair_legacy_metadata(bid):
                    repaired += 1
                    entry = self.get_backup(bid)
                    if entry is not None:
                        dirty.add(entry.game_id)
                else:
                    failures += 1
            except Exception as e:
                failures += 1
                logger.warning(f"Legacy repair failed for {bid}: {e}")
        for gid in dirty:
            try:
                self._save_game_index(gid)
            except Exception as e:
                logger.warning(f"Could not persist legacy repair for {gid}: {e}")
        if repaired:
            logger.info(f"Legacy backup repair: {repaired} fixed, {failures} failed")
        # Second repair pass: orphan entries whose save_paths still hold the
        # absolute collection copy (zip source) are archive-only. Rewrite them
        # to the destination/zip-root label the manual dialog records today,
        # and fold the count into the total so the self-check reports it.
        try:
            entries, paths = self.repair_legacy_origin_paths()
            repaired += entries
        except Exception as e:
            logger.warning(f"Legacy origin-path repair failed: {e}")
            failures += 1
        # Third repair pass: a library game whose computed_folder_name changed
        # keeps its old backups in the old folder, invisible to dedup (the
        # index was written to the folder of the oldest entry) → every Backup
        # Tutti re-creates the game. Migrate those zips into the current
        # folder so the self-check actually heals the symptom instead of only
        # repairing pre-manifest metadata.
        try:
            moved = self.repair_stale_backup_folders()
            repaired += moved
        except Exception as e:
            logger.warning(f"Stale-folder repair failed: {e}")
            failures += 1
        # Fourth repair pass: manual saves recorded the whole collection
        # folder as the game name, store labels and all ("… KAGURA", "… -
        # STEAM", "… mtl"). Strip that trailing publisher noise from the
        # registered title and re-home the folder, so the self-check heals
        # the names the manual add dialog left behind.
        try:
            titles = self.repair_orphan_title_noise()
            repaired += titles
        except Exception as e:
            logger.warning(f"Orphan-title noise repair failed: {e}")
            failures += 1
        # Branch pass: pre-restore safety copies made before they were tagged
        # are still in the main history (see is_side_backup). Done BEFORE the
        # planned_deletion backfill below, so the expiry it stamps is already
        # computed per line.
        try:
            retagged = self.repair_pre_restore_tags()
            repaired += retagged
        except Exception as e:
            logger.warning(f"Pre-restore tag repair failed: {e}")
            failures += 1
        # Fifth repair pass: backups from before planned_deletion existed
        # (or that the daily retention sweep hasn't reached yet — see
        # BackupEntry.planned_deletion's own docstring) carry no expiry
        # stamp at all. Left alone, the sweep only backfills a game's stamp
        # the next time ITS OWN pass happens to reach it — folding the
        # backfill into the same self-check that already repairs other
        # legacy metadata means it also runs from the manual ⚕️ button and
        # the weekly scheduled sweep, not only the daily retention one.
        try:
            stamped = self.backfill_planned_deletion()
            repaired += stamped
        except Exception as e:
            logger.warning(f"planned_deletion backfill failed: {e}")
            failures += 1
        return repaired, failures

    def repair_pre_restore_tags(self) -> int:
        """Tag the pre-restore safety copies that were made before restore_backup
        tagged them, so they join the side branch (is_side_backup) instead of
        the main history. They carry no marker — only the note a restore gave
        them, in the language the app was in at the time — so the note is
        matched against every locale's wording. Only untagged rows are touched;
        a pure relabel of local bookkeeping, so nothing is flagged for publish.
        Returns how many were tagged."""
        import json as _json
        notes: set[str] = set()
        try:
            from i18n import _I18N_DIR
            for f in _I18N_DIR.glob("*.json"):
                try:
                    with open(f, encoding="utf-8") as fh:
                        v = (_json.load(fh).get("backup") or {}).get("pre_restore_safety")
                except (OSError, ValueError):
                    continue
                if v:
                    notes.add(str(v).strip().casefold())
        except Exception:
            return 0
        if not notes:
            return 0
        dirty: set[str] = set()
        count = 0
        with _index_lock:
            for b in self._index:
                meta = b.cloud_metadata or {}
                if meta.get("pre_restore_safety"):
                    continue
                if (b.note or "").strip().casefold() in notes:
                    b.cloud_metadata = {**meta, "pre_restore_safety": True}
                    dirty.add(b.game_id)
                    count += 1
        for gid in dirty:
            self._save_game_index(gid, mark_unpublished=False)
        if count:
            logger.info(f"Tagged {count} earlier pre-restore safety copy(ies) as side-branch")
        return count

    def backfill_planned_deletion(self) -> int:
        """Stamp ``planned_deletion`` on every backup missing it. Returns
        the number of GAMES touched (each ``_enforce_limits`` call handles
        every backup for that game in one pass, and may also delete any
        that are already overdue — the same as it would on its own normal
        schedule, just not deferred until that game's next backup).

        A P2P archive's game_id is entirely made up of "p2p" entries (see
        ui.p2p_receive_service) — routed to enforce_p2p_limits
        instead, so an archive that predates this stamp, or that a sweep
        hasn't reached yet, gets judged against p2p_max_per_game /
        p2p_retention_days rather than the regular backup policy.
        """
        with _index_lock:
            unstamped = [b for b in self._index if not b.planned_deletion]
            p2p_ids = {b.game_id for b in unstamped if b.origin == "p2p"}
            game_ids = {b.game_id for b in unstamped} - p2p_ids
        for game_id in game_ids:
            self._enforce_limits(game_id)
        for game_id in p2p_ids:
            self.enforce_p2p_limits(game_id)
        return len(game_ids) + len(p2p_ids)

    def repair_stale_backup_folders(self) -> int:
        """Move each library game's backups that still live under an OLD
        folder name into the game's CURRENT computed folder.

        A game whose ``computed_folder_name`` changed keeps its old zips in
        the old folder forever: Backup Tutti never passes name_history, and
        even the name-history migration can't find a folder name that was
        never recorded there. The index then keeps pointing at the old folder
        and the game is re-backed-up on every run. This pass — run from the
        ``backup_index`` self-check — migrates them based on the ACTUAL index,
        exactly like ``create_backup`` does for the folder it writes into.

        Returns how many zips were relocated (0 when nothing to do).
        """
        from core.library import get_library
        try:
            lib = get_library()
        except Exception as e:
            logger.warning(f"Stale-folder repair skipped (no library): {e}")
            return 0
        with _index_lock:
            game_ids = {b.game_id for b in self._index}
        total = 0
        for gid in sorted(game_ids):
            try:
                entry = lib.get_by_id(gid)
            except Exception:
                entry = None
            if entry is None:
                continue
            current = entry.computed_folder_name or get_install_folder_name(
                entry.exe_path or "", entry.name, gid)
            if not current:
                continue
            try:
                total += self._migrate_stale_backup_folders(gid, current)
            except Exception as e:
                logger.warning(f"Stale-folder repair failed for {gid}: {e}")
        if total:
            logger.info(f"Stale-folder repair: {total} backup(s) relocated")
        return total

    def _repair_entry_title_noise(self, entry: BackupEntry) -> bool:
        """Strip a trailing store/publisher label off an orphan backup's title.

        Reads the title REGISTERED in the index (``game_name``) — never
        re-derived from the folder, which would only reproduce the noise —
        and, when it ends on release decoration (a store label, a language
        marker, a separated "Steam"), rewrites the entry with the clean title
        and moves the backup folder to match. Only the tail after the last
        ``-`` delimiter or version is eligible; the title before it is never
        touched. Returns True when the entry changed.
        """
        from core.game_sources.common import strip_publisher_noise
        from core.constants import get_folder_name_for_save
        clean = strip_publisher_noise(entry.game_name)
        if not clean or clean == entry.game_name:
            return False
        old_folder = self._game_folder_for_entry(entry)
        with _index_lock:
            for b in self._index:
                if b.backup_id == entry.backup_id:
                    b.game_name = clean
                    break
        new_base = get_folder_name_for_save(clean, "", "")
        new_folder = self._unique_backup_folder(new_base)
        if old_folder and new_folder and new_folder != old_folder:
            self._move_game_zips(entry.game_id, old_folder, new_folder)
        self._save_game_index(entry.game_id)
        logger.info(
            f"Backup {entry.backup_id}: title '{entry.game_name}' → '{clean}'")
        return True

    def repair_orphan_title_noise(self) -> int:
        """Strip store/publisher labels from every orphan backup's title.

        The self-check companion of the per-entry repair used by manual
        verification: manual saves recorded the whole collection folder as
        the game name, store labels and all. Returns how many titles were
        cleaned.
        """
        count = 0
        for entry in self.get_orphan_backups():
            try:
                if self._repair_entry_title_noise(entry):
                    count += 1
            except Exception as e:
                logger.warning(
                    f"Orphan-title repair failed for {entry.backup_id}: {e}")
        if count:
            logger.info(f"Orphan-title repair: {count} title(s) cleaned")
        return count

    def _legacy_origin_label(self, entry: BackupEntry, i: int) -> str:
        """Label a legacy orphan save_path should be rewritten to, or "".

        Old manual backups recorded the absolute collection copy path (the
        zip *source*, e.g. ``D:\\Games\\Saves\\Game``) as save_paths. A
        restore then treats the backup as archive-only. The manual dialog
        today records the destination / zip-root label instead; this derives
        the same label for an existing entry:

          - chain resolves to a profile destination → that destination
          - path already under this machine's user profile → a LIVE
            destination, never an origin → keep ("" = no rewrite)
          - otherwise the absolute path is a collection origin → the
            folder name (zip-root label)
        """
        sp = entry.save_paths or []
        if i >= len(sp):
            return ""
        p = sp[i]
        if not p:
            return ""
        try:
            if not Path(p).is_absolute():
                return ""     # already a label
        except (OSError, ValueError):
            return ""
        chain = ""
        try:
            cc = entry.content_chains or []
            sc = entry.save_chains or []
            if i < len(cc):
                chain = (cc[i] or "").strip()
            if not chain and i < len(sc):
                chain = (sc[i] or "").strip()
        except Exception:
            chain = ""
        if chain:
            try:
                from core.manual_paths import profile_destination
                dest = profile_destination(chain)
            except Exception:
                dest = None
            if dest is not None:
                return str(dest)
        try:
            home = os.path.expanduser("~")
            if home and os.path.normcase(p).startswith(os.path.normcase(home)):
                return ""     # live destination under the profile — keep
        except Exception:
            pass
        try:
            return Path(p).name or p
        except Exception:
            return ""

    def _repair_entry_origin_paths(self, entry: BackupEntry) -> int:
        """Rewrite *entry*'s legacy origin save_paths in place.

        Returns how many paths were rewritten (0 = nothing to do).
        """
        sp = list(entry.save_paths or [])
        if not sp:
            return 0
        new_sp = list(sp)
        for i in range(len(sp)):
            label = self._legacy_origin_label(entry, i)
            if label and label != sp[i]:
                new_sp[i] = label
        if new_sp == sp:
            return 0
        entry.save_paths = new_sp
        return sum(1 for a, b in zip(sp, new_sp) if a != b)

    def repair_legacy_origin_paths(self) -> tuple[int, int]:
        """Rewrite every orphan entry's absolute collection-origin paths.

        Returns ``(entries_rewritten, paths_rewritten)``. Runs as part of the
        startup self-checks (via repair_legacy_backups) and of the manual
        "Verifica Backup" per-entry check, so both maintenance paths converge
        on the same label the manual dialog records on write.
        """
        with _index_lock:
            targets = [b for b in self._index if self.is_orphan_entry(b)]
        entries_rewritten = 0
        paths_rewritten = 0
        dirty: set[str] = set()
        for entry in targets:
            try:
                n = self._repair_entry_origin_paths(entry)
                if n:
                    entries_rewritten += 1
                    paths_rewritten += n
                    dirty.add(entry.game_id)
            except Exception as e:
                logger.warning(f"Origin-path repair failed for {entry.backup_id}: {e}")
        for gid in dirty:
            try:
                self._save_game_index(gid)
            except Exception as e:
                logger.warning(f"Origin-path repair save failed for {gid}: {e}")
        if entries_rewritten:
            logger.info(
                f"Legacy origin-path repair: {entries_rewritten} entries, "
                f"{paths_rewritten} path(s) rewritten"
            )
        return entries_rewritten, paths_rewritten

    def verify_backup(
        self,
        backup_id: str,
        deep: bool = False,
        *,
        persist: bool = True,
        repair_legacy: bool = True,
    ) -> tuple[str, str]:
        """Check that a backup is still what it claims to be.

        Returns ``(state, detail)`` and records both on the entry, so the list
        can show it without re-checking. States are documented on BackupEntry.

        Two levels, because they cost very differently:

        - shallow (default): the archive opens and EVERY member passes its
          CRC32 — zipfile.testzip() does that natively, and it is what catches
          the realistic failures (a truncated upload, a half-written file, bit
          rot). Then the manifest's file list is checked against the archive's,
          which catches a member that went missing.
        - deep: additionally re-hashes every member and compares it with the
          sha256 recorded when the backup was made. That catches an archive
          that is internally consistent but no longer holds the same bytes —
          rare, and it costs a full read of the archive, so it is opt-in.

        A backup made before per-file manifests existed has nothing to compare
        against; it still gets the CRC check, and "ok" then means exactly that.
        With *repair_legacy*, such a backup is upgraded in place: the manifest,
        save hash and mtime/count metadata are rebuilt from the archive, so the
        next backup/sync preflight can compare against real values instead of
        treating the game as permanently "changed".

        *persist*: when False, update the in-memory index only — batch callers
        flush with ``_save_game_index`` once per game (avoids rewriting the
        same index.json after every zip on a huge library).
        """
        import zipfile

        entry = self.get_backup(backup_id)
        if entry is None:
            return "missing", "no such backup"

        zp = Path(entry.zip_path)
        state, detail = "ok", ""
        try:
            if not zp.exists():
                state, detail = "missing", zp.name
            elif not zipfile.is_zipfile(zp):
                state, detail = "corrupt", _say('backup.verify_not_zip')
            else:
                with zipfile.ZipFile(zp) as zf:
                    # testzip unpacks every member to check it: a zip bomb is
                    # refused first, and reads as corrupt (it is a BadZipFile).
                    from core.zip_guard import check_archive, hash_member
                    check_archive(zf)
                    bad = zf.testzip()
                    if bad is not None:
                        state, detail = "corrupt", bad
                    else:
                        manifest = (entry.cloud_metadata or {}).get("file_manifest") or {}
                        # Manifest keys are built with os.sep (backslash on
                        # Windows); zip entries are always stored with "/".
                        # Comparing them raw reports every nested file as
                        # missing — which is to say, it condemns almost every
                        # healthy backup on Windows.
                        by_norm = {n.replace("\\", "/"): n for n in zf.namelist()}
                        gone = [n for n in manifest
                                if n.replace("\\", "/") not in by_norm]
                        if gone:
                            state = "changed"
                            detail = _say('backup.verify_files_missing',
                                          count=len(gone), example=gone[0])
                        elif deep and manifest:
                            for arc, fp in manifest.items():
                                want = self._fp_content(fp)
                                if not want:
                                    continue      # legacy fingerprint, nothing to compare
                                real = by_norm.get(arc.replace("\\", "/"), arc)
                                got = hash_member(zf, real)
                                if got != want:
                                    state, detail = "changed", arc
                                    break
        except zipfile.BadZipFile as e:
            state, detail = "corrupt", str(e)[:80]
        except OSError as e:
            state, detail = "corrupt", str(e)[:80]

        stamp = datetime.utcnow().isoformat()
        with _index_lock:
            for b in self._index:
                if b.backup_id == backup_id:
                    b.verify_state, b.verify_at, b.verify_detail = state, stamp, detail
                    break
        # Legacy upgrade: an archive that verifies ok but predates per-file
        # manifests is rewritten in place — manifest + save_hash + mtime/count
        # derived from the zip — so future preflights have real values to
        # compare against. This is the "index construction" repair.
        if state == "ok" and repair_legacy and not (
            (entry.cloud_metadata or {}).get("file_manifest")
            and (entry.cloud_metadata or {}).get("save_hash")
        ):
            try:
                self._repair_legacy_metadata(entry.backup_id)
            except Exception as e:
                logger.warning(f"Legacy metadata repair failed for {backup_id}: {e}")
        # Legacy origin paths: an orphan entry whose save_paths still hold the
        # absolute collection copy (zip source) is archive-only — the manual
        # dialog records the destination/zip-root label today. Rewrite in
        # place so manual "Verifica Backup" converges on the same shape.
        if repair_legacy and self.is_orphan_entry(entry):
            try:
                n = self._repair_entry_origin_paths(entry)
                if n:
                    logger.info(
                        f"Backup {backup_id}: {n} origin path(s) rewritten")
                    # get_backup() returned a deepcopy — write the result back
                    # onto the real index entry.
                    with _index_lock:
                        for b in self._index:
                            if b.backup_id == backup_id:
                                b.save_paths = entry.save_paths
                                break
            except Exception as e:
                logger.warning(f"Origin-path repair failed for {backup_id}: {e}")
        # Registered title noise: a manual backup whose game_name still ends
        # on a store/publisher label ("… KAGURA", "… - STEAM") gets the clean
        # title here too, so manual "Verifica Backup" converges on the same
        # shape as the startup self-check.
        if repair_legacy and self.is_orphan_entry(entry):
            try:
                self._repair_entry_title_noise(entry)
            except Exception as e:
                logger.warning(f"Title-noise repair failed for {backup_id}: {e}")
        if persist:
            self._save_game_index(entry.game_id)
        if state != "ok":
            logger.warning(f"Backup {backup_id} verify: {state} ({detail})")
        else:
            logger.info(f"Backup {backup_id} verified ok"
                        + (" (deep)" if deep else ""))
        return state, detail

    # Re-checking an archive that was "ok" this recently is almost always
    # wasted read bandwidth; callers can force a full pass with skip_recent_hours=0.
    _VERIFY_SKIP_RECENT_HOURS = 12.0

    def verify_backups(
        self,
        backup_ids: list,
        deep: bool = False,
        cancel=None,
        on_one=None,
        *,
        throttle_s: float | None = None,
        skip_recent_hours: float | None = None,
    ) -> dict:
        """Verify several backups. Returns ``{backup_id: (state, detail)}``.

        *cancel* is anything with ``is_set()`` (a threading.Event): checked
        between backups so a long run stops promptly. *on_one* is called with
        ``(backup_id, state, detail)`` after each one, for progress.

        Index files are flushed once per affected game at the end (not after
        every zip). Between real CRC checks a short adaptive sleep may yield
        the disk on weak machines (0 on capable ones); backups still marked
        ``ok`` within *skip_recent_hours* are reused.
        """
        import time as _time

        if throttle_s is None:
            from core.concurrency import verify_throttle_s
            throttle_s = verify_throttle_s()
        if skip_recent_hours is None:
            skip_recent_hours = self._VERIFY_SKIP_RECENT_HOURS

        out: dict = {}
        dirty_games: set[str] = set()
        skip_cutoff = None
        if skip_recent_hours and skip_recent_hours > 0:
            skip_cutoff = (
                datetime.utcnow() - timedelta(hours=float(skip_recent_hours))
            )

        for bid in backup_ids:
            if cancel is not None and cancel.is_set():
                break

            entry = self.get_backup(bid)
            if entry is None:
                state, detail = "missing", "no such backup"
                out[bid] = (state, detail)
                if on_one is not None:
                    try:
                        on_one(bid, state, detail)
                    except Exception:
                        logger.debug("verify progress callback failed", exc_info=True)
                continue

            # Fresh "ok" → skip the zip open (biggest win on re-runs).
            if (
                skip_cutoff is not None
                and (entry.verify_state or "") == "ok"
                and entry.verify_at
            ):
                try:
                    at = datetime.fromisoformat(entry.verify_at)
                    if at.tzinfo is not None:
                        at = at.replace(tzinfo=None)
                    if at >= skip_cutoff:
                        state = entry.verify_state or "ok"
                        detail = entry.verify_detail or ""
                        out[bid] = (state, detail)
                        if on_one is not None:
                            try:
                                on_one(bid, state, detail)
                            except Exception:
                                logger.debug(
                                    "verify progress callback failed", exc_info=True)
                        continue
                except (ValueError, TypeError):
                    pass

            state, detail = self.verify_backup(
                bid, deep=deep, persist=False, repair_legacy=True)
            dirty_games.add(entry.game_id)
            out[bid] = (state, detail)
            if on_one is not None:
                try:
                    on_one(bid, state, detail)
                except Exception:
                    logger.debug("verify progress callback failed", exc_info=True)
            if throttle_s and throttle_s > 0:
                _time.sleep(float(throttle_s))

        for gid in dirty_games:
            try:
                self._save_game_index(gid)
            except Exception as e:
                logger.warning(f"Could not persist verify results for {gid}: {e}")
        return out

    @staticmethod
    def compute_deletions(
        entries: list[BackupEntry],
        max_backups: int,
        retention_days: int,
        min_kept: int,
    ) -> set[str]:
        """Determine which backup IDs should be deleted to respect limits.

        Reusable for both local and cloud enforcement.  *entries* must all
        belong to the same game.  Returns a set of backup_ids to remove.
        """
        cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=retention_days)
        game_backups = sorted(entries, key=lambda b: b.created_dt)
        to_delete: set[str] = set()

        # Step 1: expired by age
        for b in game_backups:
            if b.created_dt < cutoff:
                to_delete.add(b.backup_id)

        # Protect newest min_kept
        if min_kept > 0:
            newest = game_backups[-min_kept:] if len(game_backups) >= min_kept else game_backups
            to_delete -= {b.backup_id for b in newest}

        # Step 2: trim by count. min_kept protects the newest here too — not
        # just from age-based deletion in Step 1 — so a low max_backups can't
        # trim below the number of backups the user asked to always keep.
        remaining = [b for b in game_backups if b.backup_id not in to_delete]
        while len(remaining) > max_backups and len(remaining) > min_kept:
            oldest = remaining.pop(0)
            to_delete.add(oldest.backup_id)

        return to_delete

    # Backups that are NOT part of the game's own history: provisional ones
    # (pre_confirmation — unconfirmed paths, an unresolved identity, a warning
    # nobody answered) and the safety copy a restore takes of what it is about
    # to overwrite (pre_restore_safety). They are a branch beside it, not part
    # of it: kept, listed and restorable, but with a retention of their own,
    # never the "newest trusted" restore target, never uploaded — and never
    # counted against the main list. Promotion (promote_pre_confirmation_
    # backups) is what merges a provisional one into the main line.
    #
    # The third kind is a version the user added BY HAND to a game that already
    # has a history: saves from somewhere else that the history does not hold,
    # which may be older than its newest. Filed as an ordinary backup it would
    # be the game's newest by date — the state the next backup, the launch
    # check and "restore the newest" all measure the live saves against — and
    # a game that has simply been played since would read as having gone back.
    MANUAL_VERSION_KEY = "manual_version"
    _SIDE_KEYS = ("pre_confirmation", "pre_restore_safety", MANUAL_VERSION_KEY)

    @classmethod
    def is_side_backup(cls, entry) -> bool:
        meta = getattr(entry, "cloud_metadata", None) or {}
        return any(meta.get(k) for k in cls._SIDE_KEYS)

    @staticmethod
    def _save_roots_changed(manifest: dict, previous: "BackupEntry | None") -> bool:
        """True when *manifest* covers different top-level folders/files than
        *previous* did — a save path added or removed, as opposed to files
        coming and going inside the ones already saved. False when there is
        nothing to compare against (a manifest-less legacy row)."""
        old = ((getattr(previous, "cloud_metadata", None) or {})
               .get("file_manifest") or {})
        if not old or not manifest:
            return False

        def _roots(m: dict) -> set:
            return {str(a).replace("\\", "/").split("/", 1)[0].casefold() for a in m}

        return _roots(manifest) != _roots(old)

    def _history_for_comparison(self, game_id: str) -> list:
        """The game's backups newest first, versions added by hand last."""
        rows = self.get_backups_for_game(game_id)
        return ([b for b in rows if not self.is_manual_version(b)]
                + [b for b in rows if self.is_manual_version(b)])

    # Set on the periodic in-game backups (and the provisional ones the same
    # timer files before a game's paths are confirmed). They repeat every few
    # minutes for as long as a game runs, which is why a list of what HAPPENED
    # — the Overview's recent activity — leaves them out; every list of
    # backups to choose from still shows them.
    TIMER_BACKUP_KEY = "auto_timer"
    _timer_notes_cache: "frozenset | None" = None

    @classmethod
    def _legacy_timer_notes(cls) -> frozenset:
        """The notes the periodic backups carried before they were marked.

        A note is translated text, so it is never how a NEW backup is told
        apart (that is the marker). This is only for the rows already on disk
        when the marker was introduced, and it reads the shipped languages
        rather than the current one: a backup made under one language is still
        listed under another.
        """
        if cls._timer_notes_cache is None:
            notes: set = set()
            try:
                import i18n as _i18n
                for path in Path(_i18n._I18N_DIR).glob("*.json"):
                    with open(path, encoding="utf-8") as fh:
                        main = (json.load(fh) or {}).get("main") or {}
                    for key in ("auto_in_game", "auto_pending_identity",
                                "auto_pending_review", "auto_pre_confirm"):
                        if main.get(key):
                            notes.add(str(main[key]).strip().casefold())
            except Exception:
                logger.debug("Could not read the periodic-backup notes", exc_info=True)
            cls._timer_notes_cache = frozenset(notes)
        return cls._timer_notes_cache

    @classmethod
    def is_timer_backup(cls, entry) -> bool:
        """Made by the periodic in-game timer (see TIMER_BACKUP_KEY)."""
        if (getattr(entry, "cloud_metadata", None) or {}).get(cls.TIMER_BACKUP_KEY):
            return True
        note = (getattr(entry, "note", "") or "").strip().casefold()
        return bool(note) and note in cls._legacy_timer_notes()

    @classmethod
    def is_manual_version(cls, entry) -> bool:
        """A version added by hand (see MANUAL_VERSION_KEY). Its date is when it
        was added, not when its saves were played — so wherever "the newest" is
        what the live saves are measured against, it is passed over."""
        return bool((getattr(entry, "cloud_metadata", None) or {}).get(cls.MANUAL_VERSION_KEY))

    def _enforce_limits(self, game_id: str):
        """Remove oldest backups when limits are exceeded.
        Always keeps at least `min_kept_backups` most recent backups regardless
        of age, so the user never loses all history.

        The main history and the side branch (provisional and pre-restore
        copies — see is_side_backup) are limited SEPARATELY, each by the same
        count and age settings. They used to share one list, so a handful of
        safety copies or unconfirmed captures took the places of real backups
        (a copy made by force is always the newest, and the newest are the
        protected ones) and pushed the oldest real one out.

        Also stamps ``planned_deletion`` on every backup that survives this
        pass — see that field's own docstring on ``BackupEntry`` for why:
        this is the one place that already sorts and classifies this
        game's whole backup set (protected-by-min_kept vs. not), so
        computing each survivor's future expiry date here, once, is what
        lets the periodic retention sweep be a cheap index scan instead of
        repeating this same per-game computation for every game on a
        timer.
        """
        config = get_config()
        max_backups    = config.get("max_local_backups",    MAX_LOCAL_BACKUPS)
        retention_days = config.get("backup_retention_days", BACKUP_RETENTION_DAYS)
        min_kept       = config.get("min_kept_backups",     MIN_KEPT_BACKUPS)

        # Hold _index_lock for the entire read-modify cycle to prevent races
        entries_to_delete: list[BackupEntry] = []
        folder_hint = ""
        stamped = False
        with _index_lock:
            game_backups = [b for b in self._index if b.game_id == game_id]
            main_line = [b for b in game_backups if not self.is_side_backup(b)]
            # A version added by hand is a line of its own. Among the safety
            # copies it would be the newest — and so the one protected — only
            # until the next restore takes a copy, and then age alone would
            # remove something the user put there on purpose. It keeps what
            # the main history keeps: the newest min_kept, whatever their age.
            manual_line = [b for b in game_backups if self.is_manual_version(b)]
            side_line = [b for b in game_backups
                         if self.is_side_backup(b) and not self.is_manual_version(b)]
            # The branch keeps its newest one whatever its age (like the main
            # line), but never more than one is *protected* — it is a safety
            # net, not history the min_kept promise is about. Except while
            # there IS no main history yet (a game in its first session, every
            # backup still provisional): then the branch is all there is, and
            # it keeps the full promise, as it always did.
            side_min_kept = min_kept if not main_line else min(min_kept, 1)
            to_delete = (
                self.compute_deletions(main_line, max_backups, retention_days, min_kept)
                | self.compute_deletions(side_line, max_backups, retention_days,
                                         side_min_kept)
                | self.compute_deletions(manual_line, max_backups, retention_days,
                                         min_kept))

            # Stamp survivors regardless of whether anything is being
            # deleted right now — a freshly-created backup needs its own
            # planned_deletion set the same way, and an existing one whose
            # protected/unprotected status just changed (new siblings
            # pushed it out of the min_kept window, or in) needs it
            # recomputed. The same sort + "newest min_kept" split
            # compute_deletions already did, reused rather than redone —
            # per line, so the branch's newest never shields a main one.
            for line, keep_n in ((main_line, min_kept), (side_line, side_min_kept),
                                 (manual_line, min_kept)):
                survivors = [b for b in line if b.backup_id not in to_delete]
                protected_ids: set[str] = set()
                if keep_n > 0:
                    by_age = sorted(survivors, key=lambda b: b.created_dt)
                    newest = by_age[-keep_n:] if len(by_age) >= keep_n else by_age
                    protected_ids = {b.backup_id for b in newest}
                for b in survivors:
                    new_val = ("" if b.backup_id in protected_ids else
                              (b.created_dt + timedelta(days=retention_days)).isoformat())
                    if b.planned_deletion != new_val:
                        b.planned_deletion = new_val
                        stamped = True

            if not to_delete:
                if stamped:
                    self._save_game_index(game_id)
                return

            # Derived BEFORE the rows go: if this prune empties the folder,
            # _save_game_index has no entry left to derive it from and would
            # return without touching index.json — leaving the pruned rows on
            # disk to be reloaded, as real-looking entries, at the next launch.
            folder_hint = self._game_folder_for_entry(
                max(game_backups, key=lambda b: b.created_dt))

            # Collect the entries before removing from index
            for b in game_backups:
                if b.backup_id in to_delete:
                    entries_to_delete.append(b)

            # Remove from index while still holding the lock
            self._index = [b for b in self._index if b.backup_id not in to_delete]

        # Disk I/O and signals outside the lock
        parents_to_check: set[Path] = set()
        failed_entries: list[BackupEntry] = []
        for entry in entries_to_delete:
            try:
                p = Path(entry.zip_path)
                if p.exists():
                    parents_to_check.add(p.parent)
                    p.unlink()
            except Exception as e:
                logger.warning(
                    f"Could not delete backup zip {entry.zip_path}: {e}; "
                    f"keeping {entry.backup_id} in the index so it isn't orphaned"
                )
                failed_entries.append(entry)

        deleted_ids = to_delete - {e.backup_id for e in failed_entries}
        if failed_entries:
            # The zip is still on disk — put the entry back so it stays
            # tracked and this prune is retried next time, instead of
            # tombstoning a backup whose file was never actually removed.
            with _index_lock:
                self._index.extend(failed_entries)

        # Tombstone pruned ids so sync never re-downloads what the local
        # retention limits just removed (download→prune→download loop).
        self._record_deleted(game_id, deleted_ids)
        for bid in deleted_ids:
            self.backup_deleted.emit(bid)
        # Clean up empty game subfolders (keep if index.json remains). The game's card (core.archive_games)
        # describes the saves and is not one of them, so it does not count as something left; it is NOT
        # removed here either - the index write below takes it with the folder only once no row is left.
        from core.archive_games import RECORD_NAME
        for parent in parents_to_check:
            try:
                if parent != BACKUP_DIR and parent.exists():
                    remaining = [f for f in parent.iterdir() if f.name not in ("index.json", RECORD_NAME)]
                    if not remaining:
                        (parent / "index.json").unlink(missing_ok=True)
                        parent.rmdir()
            except Exception:
                pass

        self._save_game_index(game_id, _folder_hint=folder_hint)

    def enforce_p2p_limits(self, game_id: str) -> None:
        """Prune old P2P-received archives for *game_id* down to the
        p2p_max_per_game / p2p_retention_days settings — a separate limit
        from the backup policy _enforce_limits applies above: that one is
        about YOUR OWN games' regular backup history, and a save someone
        else keeps sending you is not the same kind of thing. The bucket
        is per GAME (see the folder-name-derived game_id in
        ui.p2p_receive_service), not per sender — two friends
        sending the same game share one limit, not one each. The newest
        is always kept regardless of age, same guarantee _enforce_limits'
        own min_kept gives its own backups.

        Called reactively after each P2P import (see
        ui.p2p_receive_service) for immediate feedback, exactly
        like _enforce_limits runs right after create_backup — but, same
        as that method, it also stamps planned_deletion on every survivor
        so a P2P archive that just sits there (no further sends for that
        game) still expires on schedule via the periodic retention sweep
        (ui.main_window._maybe_run_backup_retention_sweep) instead of only
        when the next send happens to reach it.
        """
        config = get_config()
        max_backups = config.get("p2p_max_per_game", 3)
        retention_days = config.get("p2p_retention_days", 7)

        zip_paths_to_delete: list[str] = []
        with _index_lock:
            game_backups = [b for b in self._index
                            if b.game_id == game_id and b.origin == "p2p"]
            to_delete = self.compute_deletions(
                game_backups, max_backups, retention_days, min_kept=1)

            survivors = [b for b in game_backups if b.backup_id not in to_delete]
            protected_ids: set[str] = set()
            by_age = sorted(survivors, key=lambda b: b.created_dt)
            newest = by_age[-1:] if by_age else []
            protected_ids = {b.backup_id for b in newest}
            stamped = False
            for b in survivors:
                new_val = ("" if b.backup_id in protected_ids else
                          (b.created_dt + timedelta(days=retention_days)).isoformat())
                if b.planned_deletion != new_val:
                    b.planned_deletion = new_val
                    stamped = True

            if not to_delete:
                if stamped:
                    self._save_game_index(game_id)
                return

            zip_paths_to_delete = [b.zip_path for b in game_backups
                                   if b.backup_id in to_delete]
            self._index = [b for b in self._index if b.backup_id not in to_delete]

        for zp in zip_paths_to_delete:
            try:
                p = Path(zp)
                if p.exists():
                    p.unlink()
            except Exception:
                pass
        self._record_deleted(game_id, to_delete)
        for bid in to_delete:
            self.backup_deleted.emit(bid)
        self._save_game_index(game_id)


_backup_mgr: BackupManager | None = None
_backup_lock = threading.Lock()


def get_backup_manager() -> BackupManager:
    global _backup_mgr
    if _backup_mgr is None:
        with _backup_lock:
            if _backup_mgr is None:
                _backup_mgr = BackupManager()
    return _backup_mgr