"""
SaveSync - Process Monitor
Detects ONLY new processes (baseline captured silently on first poll).
Uses (pid, create_time) as identity to disambiguate same-name executables.
Self-excludes via own PID comparison.
"""
import copy
import logging
import os
import platform
import re
import signal
import sys
import threading
import time
import atexit
from collections import OrderedDict
from pathlib import Path
from typing import Any, Optional

from PySide6.QtCore import QObject, QTimer, Signal

try:
    import psutil
    PSUTIL_AVAILABLE = True
except ImportError:
    PSUTIL_AVAILABLE = False
    logging.warning("psutil not available - process monitoring disabled")

from core.config_manager import get_config
from core.exe_stems import NEVER_A_GAME_PROCESS_STEMS as _NEVER_A_GAME_PROCESS_STEMS
from core.exe_stems import expand_stems, is_crash_handler_name, stem_in
from core.library import get_library, GameEntry

logger = logging.getLogger(__name__)

_IS_WINDOWS = platform.system() == "Windows"
_OWN_PID    = os.getpid()

# Process name stems (lower, no extension) that are always ignored.
#
# Two halves. The vendor/system half is written out below. The
# "ships beside an application, never a game" half — installers, updaters,
# crash handlers — comes from core.exe_stems, shared with the folder scan
# and the save detector's generic-stem list: those two already rejected
# GameUpdate.exe while the monitor still announced it as a game the user
# had launched, which is exactly the drift a shared vocabulary removes.
_SYSTEM_STEMS: frozenset[str] = _NEVER_A_GAME_PROCESS_STEMS | frozenset({
    "system", "svchost", "explorer", "taskmgr", "dwm", "winlogon",
    "lsass", "services", "smss", "csrss", "wininit", "spoolsv",
    "runtimebroker", "searchindexer", "sihost", "ctfmon", "audiodg",
    "fontdrvhost", "dllhost", "msiexec", "wuauclt", "securityhealthsystray",
    "smartscreen", "shellexperiencehost", "startmenuexperiencehost",
    "textinputhost", "searchapp", "microsoftedge", "msedge", "brave", "msedgewebview2",
    "savesync", "main", "__main__",
    "python", "python3", "pythonw", "python3w", "pyside6",
    "cmd", "powershell", "pwsh", "conhost", "wt", "windowsterminal",
    "bash", "sh", "zsh", "fish",
    "steam", "epicgameslauncher", "goggalaxy", "origin",
    "upc", "battlenet", "playnite", "xboxgamebar", "gamebar",
    "eadesktop", "ubisoftconnect", "rockstargameslauncher",
    "bethesdalauncher", "itchio", "taskhostw", "werfault", "wermgr",
    "nvsphelper64", "nvcontainer", "nvdisplay.container",  # NVIDIA
    "amdrsserv", "amddvr", "radeonsoft",  # AMD
    "gamebarpresencewriter", "elevation_service", "identity_helper",  # Xbox Game Bar
    "servicehost", "hostservice", "comppkgsrv",  # Windows service hosts
    "searchhost", "widgetservice", "widgets",  # Windows 11 widgets
    "phoneexperiencehost", "yourphone", "lockapp",
    "applicationframehost", "systemsettings", "settingsynchost",
    "backgroundtaskhost", "backgroundtransferhost",
    "msedgeupdate", "googleupdate",  # Browser updaters
    "microsoftedgeupdate", "bravesoftware", "brave-browser",
    "egui", "eeclnt", "eservicehost", "ekrn",  # ESET antivirus
    "securityhealthservice", "sgrmbroker", "mpcmdrun",  # Windows Security
    "onedrive", "filesync", "filesyncshell64",  # OneDrive client (not a game)
    "onedrivestandaloneupdater", "filecoauth", "microsoft.sharepoint",  # OneDrive satellites
    "msmpeng", "mpdefender", "mpdefendercoreservice",  # Defender engine
    "epiconlineservices", "adguard",  # families, satellites covered by suffix
    "acrobat", "acrord32", "acrotray", "acrocef",  # Adobe Acrobat family
    "adobecollabsync", "adobearm", "armsvc", "adobeipcbroker",  # Adobe services
    "epicwebhelper", "epiconlineserviceshost", "crashreport",  # Epic launcher helpers
    "epiconlineservicesuihelper", "epiconlineservicesinstallhelper",

    "discord", "discordptb", "discordcanary",  # Chat apps
    "spotify", "slack", "teams", "telegram",
    "winrar", "7z", "7za", "7zfm", "7zg", "7zip",  # Archives
    "chrome", "firefox",  # Common utilities and browsers
    # Only essential system processes - let runtime filter handle the rest
    # "rundll32", "conhost",
})

_MIN_EXE_BYTES = 64 * 1024    # < 64 KB → almost certainly not a game
_MIN_RUNTIME_SECONDS = 6    # Process must run at least 6 seconds to be considered a game (avoid borderline 10s cases)


def _runtime_check_delay_ms(pid: int) -> int:
    """How long until *pid* has been up _MIN_RUNTIME_SECONDS.

    The poll is often seconds apart (up to 12 s when nothing is running), so a
    process is usually already well into its first seconds when it is first
    seen. Waiting a full threshold from THAT moment made every launch
    notification late by exactly the lag it had already spent: seen after 9 s,
    announced after 15+. Waiting only for what is left announces it as soon as
    it has run long enough."""
    try:
        up = time.time() - psutil.Process(pid).create_time()
    except Exception:
        up = 0.0
    return int(max(0.3, _MIN_RUNTIME_SECONDS - up + 0.3) * 1000)

# How long a candidate exe that didn't pan out (see _candidate_last_seen)
# stays exempt from getting ANOTHER confirmation timer scheduled for it.
# A few minutes: comfortably longer than the handful of seconds a rapidly
# respawning helper process lives and dies on, short enough that a real
# game which merely crashed on its first attempt is evaluated fully again
# well within the same play session.
_CANDIDATE_COOLDOWN_S = 180.0
# Bound on _candidate_last_seen itself, so a machine that genuinely runs
# hundreds of distinct short-lived non-game processes over a long session
# doesn't grow this dict forever — same idea as _proc_resolved_cache's cap.
_CANDIDATE_CACHE_MAX = 512

# Bounds for the tracked-process watchdog (see _tracked_watchdog). The
# interval itself is DERIVED from the user's own "Process scan interval"
# rather than fixed, for the reason process_poll_multiplier documents about
# that setting: it is applied on top of their choice, never instead of it.
# Somebody who sets 60 seconds is asking SaveSync to be quiet, and a fixed
# 700 ms timer would be waking the process eighty times more often than they
# asked, however little each wake does.
#
# The floor keeps it useful (there is no point being slower than the poll it
# exists to pre-empt) and the ceiling keeps a very slow setting from turning
# exit detection back into minutes.
_WATCHDOG_MIN_MS = 500
_WATCHDOG_MAX_MS = 5000

# A process snapshot that has been "in flight" this long was lost, not slow. A
# full pass over the process table takes tens to hundreds of milliseconds; the
# only ways to run past this are a call that never returns (the system went to
# sleep in the middle of it, a driver that stopped answering) or a thread that
# died without saying so. Until now the flag that stops two passes overlapping
# was only cleared by a pass FINISHING, so one lost pass silenced the monitor —
# no new game, no unknown-game queue, no exit — for the rest of the session.
_SNAPSHOT_STUCK_S = 20.0
# The watchdog ticks every few seconds while the monitor runs. A gap this much
# longer between two ticks means the whole process was not running: the system
# slept (or the app was frozen), and whatever was in flight cannot be trusted.
_RESUME_GAP_S = 30.0


def _watchdog_interval_ms() -> int:
    """How often to ask whether the tracked pids are still alive."""
    try:
        base = float(get_config().get("process_poll_interval", 1)) * 1000.0
    except Exception:
        base = 1000.0
    return int(max(_WATCHDOG_MIN_MS, min(_WATCHDOG_MAX_MS, base / 2.0)))


# Identity of a process = (pid, create_time_rounded)
ProcessKey = tuple[int, float]


def _stem(name: str) -> str:
    return Path(name).stem.lower().strip()


# Words a program appends to its OWN name for the satellites it ships. Used
# ONLY to strip a tail off a stem and test what is left against the ignore
# list, so "onedrivelauncher" can be recognised as OneDrive's while
# "steamworlddig" stays a game: "worlddig" is not one of these.
_HELPER_SUFFIXES: frozenset[str] = frozenset({
    "update", "updater", "standaloneupdater", "autoupdate", "setup",
    "installer", "install", "uninstall", "bootstrapper", "launcher",
    "helper", "webhelper", "userhelper", "uihelper", "installhelper",
    "service", "services", "svc", "host", "agent", "tray", "sync",
    "broker", "monitor", "watcher", "daemon", "server", "client",
    "crashhandler", "crashreporter", "crashpad", "reporter", "notifier",
    "elevation", "elevationservice", "core", "coreservice", "config",
    "shell", "ui", "gui", "cli", "console", "engine",
    "delta", "patch", "runtime",
    "browser", "extension",  # Adguard.BrowserExtensionHost and kin
    "x64", "x86", "64", "32",
})
# Below this, a stem is too short to be a safe FAMILY name for the two
# fuzzy rules: "sh", "wt", "main" and friends would start matching games.
# They still work as exact matches, which is how they got on the list.
_MIN_FAMILY_LEN = 5
# A separator-cut prefix only counts when EVERY piece after it looks like a
# satellite (helper word / version / install id). Without that, "brave-souls"
# and "steam-hunters" would be swallowed by "brave"/"steam" — game titles,
# not browser/launcher helpers. Edge Runner is already safe (the list has
# msedge/microsoftedge, never bare "edge"), but the same shape of collision
# is real for every short brand on the list.
_SATELLITE_PART = re.compile(
    r"^(?:"
    r"v?[0-9]+(?:\.[0-9]+)*"   # 150 / 150.0.4078.99 / v5 (an installer's "<App>_v5.1.7_x64")
    r"|windows|win64|win32|amd64|arm64"   # the platform an installer names: "<App>-1.18.2-windows-x86-64"
    r"|[0-9a-f]{8,}"         # install GUIDs, hex blobs
    r")$",
    re.IGNORECASE,
)


def _part_is_satellite(part: str) -> bool:
    """One dotted/hyphenated piece of a satellite name.

    Helpers are often glued together without a separator
    (BrowserExtensionHost); peel known helper suffixes from the right until
    nothing is left. A leftover that is not itself a helper ("souls",
    "hunters") means this is a title, not a satellite.
    """
    pl = (part or "").lower()
    if not pl:
        return True
    if pl in _HELPER_SUFFIXES or _SATELLITE_PART.fullmatch(pl):
        return True
    # Longest suffix first so "webhelper" wins over "helper".
    suffixes = sorted(_HELPER_SUFFIXES, key=len, reverse=True)
    while pl:
        if pl in _HELPER_SUFFIXES or _SATELLITE_PART.fullmatch(pl):
            return True
        for suffix in suffixes:
            if len(pl) > len(suffix) and pl.endswith(suffix):
                pl = pl[:-len(suffix)]
                break
        else:
            return False
    return True


def _tail_is_satellite(tail: str) -> bool:
    """True when *tail* is only helper/version tokens — not a game title."""
    parts = [p for p in re.split(r"[._\-]+", tail) if p]
    return all(_part_is_satellite(p) for p in parts) if parts else True


def _stem_ignored(stem: str, *stem_sets) -> bool:
    """True when *stem* names a listed program, or a satellite of one.

    An exact match is not enough on Windows, where a program ships a small
    fleet under its own name: OneDrive alone runs OneDrive.Sync.Service,
    OneDriveLauncher, OneDriveSetup, FileSyncHelper. With "onedrive" listed
    and only whole-stem equality tested, every one of those was announced as
    a possible game — the ignore list looked ignored.

    Two more rules, both anchored so a listed name can never swallow an
    unrelated one that merely starts the same way:
      • a leading part on a separator boundary whose REMAINDER is only
        helper/version tokens ("microsoftedge_x64_151.0…" → microsoftedge,
        "brave_installer-delta-x64" → brave) — "brave-souls" does NOT match;
      • the name minus one of the suffixes programs give their own helpers
        ("onedrivelauncher" → onedrive, "steamwebhelper" → steam).
    """
    if not stem:
        return False

    def _listed(value: str) -> bool:
        return any(value in s for s in stem_sets)

    if _listed(stem):
        return True
    # Leading segments, longest first. A SPACE is not a separator here —
    # service executables don't use one, game titles do, and treating it as
    # one made "System Shock 2.exe" a satellite of "system".
    marks = [i for i, ch in enumerate(stem) if ch in "._-"]
    for cut in reversed(marks):
        head, tail = stem[:cut], stem[cut + 1:]
        if (len(head) >= _MIN_FAMILY_LEN and _listed(head)
                and _tail_is_satellite(tail)):
            return True
    # Whole name minus a helper suffix.
    for suffix in _HELPER_SUFFIXES:
        if len(stem) > len(suffix) and stem.endswith(suffix):
            head = stem[:-len(suffix)].rstrip("._-")
            if len(head) >= _MIN_FAMILY_LEN and _listed(head):
                return True
    return False


def _process_stem_ignored(stem: str, *extra_sets) -> bool:
    """A process the monitor leaves out by its name: a listed program or a satellite of one (_stem_ignored over
    _SYSTEM_STEMS and *extra_sets*), or a crash reporter by what its name says (core.exe_stems.is_crash_handler_name -
    "BraveCrashHandler64", "UnityCrashHandler64", "CrashReportClient"...). A program of the library is followed whatever
    SaveSync's lists say, never against the player's own (see ProcessMonitor._library_programs)."""
    return _stem_ignored(stem, _SYSTEM_STEMS, *extra_sets) or is_crash_handler_name(stem)


# ── Never proposed as a new game ─────────────────────────────────────────────
#
# Programs that are never a game, kept from being ANNOUNCED as an unknown one
# (_is_plausible_game) - each found running long enough to be offered, and
# answered "don't show again" one by one. Deliberately NOT in _SYSTEM_STEMS:
# that set also decides whether a LIBRARY game is tracked, and core.watcher
# reuses it to veto save-path components, where words like "code", "find" or
# "local" are ordinary folder names. Here a rule can only ever cost an offer.

# Everyday applications, by name (any spelling - see core.exe_stems.stem_in;
# a satellite of one, "<name>.Client" / "<name>Service", goes with it).
_NOT_A_GAME_APP_STEMS = expand_stems({
    # editors and developer tools that run from their own folders
    "cursor", "windsurf", "antigravity", "antigravity ide", "github desktop",
    "notepad++", "language server", "language server windows x64", "upx",
    "chrome native host",
    # office, media, downloads, utilities
    "excel", "winword", "powerpnt", "outlook", "onenote",
    "potplayer", "potplayer64", "potplayer mini", "potplayer mini64", "audacity",
    "biglybt", "biglybt tor", "localsend", "localsend app",
    "4k video downloader plus", "youtube downloader", "qtwebengineprocess",
    "windirstat", "lockhunter", "wise care 365", "uninstalr", "adwcleaner", "dnsjumper",
    "nearby share", "nearby share launcher", "protonvpn",
    # launchers' overlays and helpers
    "gameoverlayui", "gameoverlayui64", "eos bootstrapper", "eos overlay renderer win64 shipping",
})

# Folders nothing but tools live in (matched on the lowercased path, "/" separators).
_NOT_A_GAME_DIRS_RE = re.compile(
    r"/git/(?:usr|mingw64|mingw32|clangarm64|cmd)/"         # Git for Windows' Unix tools: ls, grep, sed, git, curl...
    r"|/(?:msys64|msys32|msys2|cygwin64|cygwin)/"
    r"|/node_modules/"
    r"|/\.[^/]+/extensions/|/resources/app/extensions/"     # an editor's extensions (.vscode, .cursor...) and bundled ones
    r"|/\.local/bin/"
    r"|/python[\d.]*/(?:scripts|lib)/|/\.?venv/scripts/"   # pip, pyinstaller and the like
    r"|/go/bin/|/go/pkg/tool/|/go-build\d*/"               # the Go toolchain, and test binaries it builds in Temp
    r"|/temp/_mei\d+/"                                      # helpers unpacked by a one-file PyInstaller app
    r"|/temp/~nsu[^/]*\.tmp/"                               # an NSIS uninstaller's own copy
    r"|/temp/\{[0-9a-f-]{36}\}/\.(?:cr|be)/"                # the WiX installer engine
    r"|/programdata/microsoft/windows defender/"
    r"|/programdata/battle\.net/agent/"
    r"|/mtool[^/]*/tool/nw\.exe$"                           # MTool's own window (a game's nw.exe stays a game)
    r"|/program files(?: \(x86\))?/(?:common files/microsoft shared|microsoft office|microsoft visual studio"
    r"|microsoft vs code|windows kits|nodejs|wsl|intel|asus|adobe|nvidia corporation|eset|proton"
    r"|google/nearbyshare)/",
    re.IGNORECASE)

# Words an installer, uninstaller or updater carries in its name, alone or glued to others: "CodeSetup-stable-3.14",
# "PotPlayerSetup64", "iFlyDownInstall", "BiglyBT_Update_4.1", "inno_updater". A game is never called that - the
# folder scan already sets these aside (core.exe_stems.INSTALLER_STEMS / UPDATER_STEMS), whole names only.
_INSTALLER_WORDS = frozenset({
    "setup", "install", "installer", "uninstall", "uninstaller", "uninst", "update", "updater",
})


def _named_like_installer(stem: str) -> bool:
    from core.constants import CAMEL_SPLIT_RE
    spaced = re.sub(CAMEL_SPLIT_RE, " ", stem or "")
    for tok in re.split(r"[\s._\-]+", spaced):
        if tok.lower().rstrip("0123456789") in _INSTALLER_WORDS:
            return True
    return False


def _own_program_dirs() -> tuple:
    """Where SaveSync's own helper programs live (its bundled Tor, the packer of a source checkout): what it starts
    itself is never a game the user launched."""
    import sys as _sys
    dirs = []
    if getattr(_sys, "frozen", False):
        mei = getattr(_sys, "_MEIPASS", "")
        if mei:
            dirs.append(mei)
    else:
        root = Path(__file__).resolve().parents[1]
        dirs += [root / "vendor", root / "packaging"]
    out = []
    for d in dirs:
        s = str(d).replace("\\", "/").lower().rstrip("/")
        if s:
            out.append(s + "/")
    return tuple(out)


_OWN_PROGRAM_DIRS: Optional[tuple] = None


def never_proposed(exe: str) -> bool:
    """True for a program that is never offered as a new game: an everyday application, a tool in a folder of
    tools, an installer or updater, or one of SaveSync's own helpers. Never consulted for a game already in the
    library."""
    global _OWN_PROGRAM_DIRS
    if not exe:
        return False
    p = Path(exe)
    if stem_in(p.stem, _NOT_A_GAME_APP_STEMS) or _stem_ignored(p.stem.lower(), _NOT_A_GAME_APP_STEMS):
        return True
    if _named_like_installer(p.stem):
        return True
    el = str(exe).replace("\\", "/").lower()
    if _NOT_A_GAME_DIRS_RE.search(el):
        return True
    if _OWN_PROGRAM_DIRS is None:
        _OWN_PROGRAM_DIRS = _own_program_dirs()
    return any(el.startswith(d) for d in _OWN_PROGRAM_DIRS)


def never_announced(exe: str) -> bool:
    """A program the monitor would not announce today: a name it ignores outright, or never_proposed. What the unknown-
    game queue drops from detections recorded before a rule covered them (ui.unknown_history.pending_entries)."""
    if not exe:
        return False
    return _process_stem_ignored(_stem(Path(exe).name)) or never_proposed(exe)


def _get_launcher_appid(pid: int) -> Optional[str]:
    """Get launcher appid from parent process command line.
    
    When a game is launched via Steam/Epic/etc., the launcher spawns the game
    process with the appid in the command line or as a URL.
    
    Returns:
        appid string if found, None otherwise
    """
    if not PSUTIL_AVAILABLE:
        return None
    
    try:
        proc = psutil.Process(pid)
        
        # Check parent process (the launcher)
        try:
            parent = proc.parent()
            if parent:
                cmdline = parent.cmdline()
                cmdline_str = " ".join(cmdline) if cmdline else ""

                # Steam: steam://rungameid/<appid> already present in command line
                if "steam://rungameid/" in cmdline_str.lower():
                    for part in cmdline:
                        if "steam://rungameid/" in part.lower():
                            return part  # full URL — use as-is
                    # Fallback: numeric id only → build canonical URL
                    for part in cmdline:
                        if part.isdigit():
                            return f"steam://rungameid/{part}"

                # Steam: -applaunch <appid> (launched from Steam client)
                if "-applaunch" in cmdline_str:
                    for i, part in enumerate(cmdline):
                        if part == "-applaunch" and i + 1 < len(cmdline):
                            appid = cmdline[i + 1]
                            if appid.isdigit():
                                return f"steam://rungameid/{appid}"

                # Epic Games Launcher
                if "epicgameslauncher" in parent.name().lower():
                    for part in cmdline:
                        if part.startswith("com.epicgames."):
                            # Return the full com.epicgames.launcher URL so the
                            # launcher can be invoked directly via appid later.
                            return f"com.epicgames.launcher://apps/{part}?action=launch"

                # GOG Galaxy: -gameId <id>
                if "goggalaxy" in parent.name().lower():
                    for i, part in enumerate(cmdline):
                        if part in ("-gameId", "--gameId") and i + 1 < len(cmdline):
                            return f"gog://game/{cmdline[i + 1]}"

                # Ubisoft Connect: numeric game id in command line
                if "ubisoft" in parent.name().lower():
                    for part in cmdline:
                        if part.isdigit() and len(part) > 5:
                            return f"ubisoft://play/{part}"

        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass

        # Started from the Steam window (its Play button, or a desktop icon): the parent is the already-running client, whose command line
        # holds no app id - but Steam puts it in the environment of every game it starts.
        try:
            # (Windows keeps the names of environment variables in capitals or not as they were set, and treats them alike: so does this)
            app_id = next((str(v).strip() for k, v in proc.environ().items() if k.lower() == "steamappid"), "")
            if app_id.isdigit() and app_id != "0":
                return f"steam://rungameid/{app_id}"
        except Exception:
            pass       # (not readable for a process we may not inspect: the install folder is the next source)
        
    except Exception:
        pass
    
    return None


# Cache for pending appid lookups (exe_path -> appid).
#
# Read-once by design (get_pending_appid pops), which means an entry whose
# exe is never matched to a library game is never collected — the only
# structure here with no bound at all. Capped rather than cleared on a timer:
# the gap between a launcher recording an appid and the game process being
# matched is seconds, and a sweep that happened to land inside it would drop
# the appid the match was waiting for. Oldest-out can't, since a fresh entry
# is by definition the newest.
_MAX_PENDING_APPIDS = 64
_pending_launcher_appids: "OrderedDict[str, str]" = OrderedDict()
_pending_appids_lock = threading.Lock()


def _remember_pending_appid(exe_path: str, appid: str) -> None:
    with _pending_appids_lock:
        _pending_launcher_appids[exe_path] = appid
        _pending_launcher_appids.move_to_end(exe_path)
        while len(_pending_launcher_appids) > _MAX_PENDING_APPIDS:
            _pending_launcher_appids.popitem(last=False)


def get_pending_appid(exe_path: str) -> Optional[str]:
    """Get and clear pending appid for an exe path."""
    with _pending_appids_lock:
        return _pending_launcher_appids.pop(exe_path, None)


def _is_wine_helper(exe: str) -> bool:
    """A program of the machinery that runs a Windows game on Linux - Wine's own (wineserver, winedevice, plugplay, xalia, …), the Steam Linux
    Runtime container's tools (pressure-vessel-wrap, srt-bwrap, pv-verify, …), the Proton builds' programs. Never a game; by place - see
    core.skip_dirs.is_wine_runtime_program."""
    from core.skip_dirs import is_wine_runtime_program
    return is_wine_runtime_program(exe)


class ProcessMonitor(QObject):
    """Emits only for processes that appear AFTER the baseline poll."""
    game_launched         = Signal(object, str)   # GameEntry, exe_path
    game_exited           = Signal(object)         # GameEntry
    unknown_game_detected = Signal(str, str)       # display_name, exe_path
    unknown_game_exited   = Signal(str)            # exe_path
    # A process matched a library entry by NAME ONLY (its own path was
    # unreadable, so nothing could confirm or contradict it). NOT tracked —
    # the user is asked first. (GameEntry, process_name)
    game_match_unverified = Signal(object, str)
    # …and that process exited before the question was answered: take the
    # prompt down, it now asks about something that no longer exists.
    # (process_name, game_id)
    game_match_unverified_gone = Signal(str, str)
    # A stem/name match found the game running from a DIFFERENT, readable
    # exe path than the one on record (its stored exe is presumably gone —
    # a reinstall, an update, a moved folder). Tracking proceeds regardless
    # (the stem match already confirmed it); this only offers the overlay's
    # "how should this be tracked" choice. (GameEntry, new_exe_path)
    game_path_changed     = Signal(object, str, object)  # GameEntry, exe_path, alt_ids
    # Worker-thread → GUI-thread hop for the process snapshot (see _poll)
    _snapshot_ready       = Signal(object)         # (epoch, dict[ProcessKey, dict])

    def __init__(self, parent=None):
        super().__init__(parent)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._poll)
        # Cheap liveness probe over the tracked pids only — see
        # _tracked_watchdog. Separate from _timer because the whole point is
        # that it runs at its own fast rate while _timer is throttled down.
        self._watchdog = QTimer(self)
        self._watchdog.setInterval(_watchdog_interval_ms())
        self._watchdog.timeout.connect(self._tracked_watchdog)
        self._snapshot_in_flight = False
        # (when the snapshot in flight began, and which one it is: an answer from
        # one that was given up on is ignored, see _poll)
        self._snapshot_started = 0.0
        self._snapshot_epoch = 0
        self._watchdog_last = time.time()
        self._snapshot_ready.connect(self._on_snapshot_ready)
        # Process→entry matching caches (see _find_entry): library lookups
        # built once per library change, per-process answers memoized.
        self._exe_lookup: Optional[dict] = None
        self._stem_lookup: Optional[dict] = None
        self._name_lookup: Optional[dict] = None
        self._proc_match_cache: dict = {}
        self._proc_resolved_cache: dict = {}
        # (process_name, game_id) pairs already put to the user this session,
        # so an unverified match is queried once, not on every launch.
        self._unverified_prompted: set = set()
        # Prompts still awaiting an answer: ProcessKey → (process_name, game_id).
        # Lets an unanswered prompt be withdrawn when its process exits.
        self._unverified_pending: dict = {}
        # (game_id, new_exe_path.casefold()) pairs already raised via
        # game_path_changed this session, so a moved/reinstalled game is
        # asked about once, not on every poll it's seen running.
        self._path_changed_prompted: set = set()
        # (game id, exe) -> alt ids: a program matched to a game by name but from a path the game does not list. Whether it is ANOTHER path, or only the
        # wrapper of the game (a launcher above it, a game below it), is told by the process tree - which is there once the process is confirmed.
        self._pending_path_changes: dict = {}
        self._suppressed_raw: set = set()
        self._suppressed_resolved: set = set()
        # Cross-poll snapshot cache: (pid, create_time) → verdict dict
        # ({"name","exe"}) or None (filtered out). (pid, create_time) is a
        # stable process identity, so for every ALREADY-SEEN process the
        # poll skips both the exe fetch (an OpenProcess per process — the
        # expensive part of process_iter) and the system-process filter;
        # steady-state polls read only pid/name/create_time. Invalidated
        # by _refresh_ignored_cache (the filter's inputs changed);
        # _snap_gen discards a snapshot raced by such a refresh.
        self._snap_verdicts: dict = {}
        self._wine_unresolved: dict = {}      # process key → polls a Wine process's program could not be told yet (see _snapshot)
        self._snap_gen = 0
        try:
            lib = get_library()
            lib.game_added.connect(self._invalidate_entry_lookup)
            lib.game_updated.connect(self._invalidate_entry_lookup)
            lib.game_removed.connect(self._invalidate_entry_lookup)
        except Exception:
            pass
        try:
            get_config().config_changed.connect(self._on_monitor_cfg_changed)
        except Exception:
            pass

        # Lock to protect shared dicts (_tracked, _running, _game_sessions, etc.)
        self._data_lock = threading.Lock()

        # ProcessKey → {name, exe}
        self._running: dict[ProcessKey, dict] = {}
        # ProcessKey → GameEntry|None
        self._tracked: dict[ProcessKey, Optional[GameEntry]] = {}
        # game_id → {"start", "last_save", "procs": set[ProcessKey]}
        # ONE session per game, no matter how many processes it spawns.
        # Games that fork worker/plugin processes (RPG Maker MZ/NW.js,
        # Chromium-based engines, launchers) would otherwise get their
        # playtime counted once per child process on exit.
        self._game_sessions: dict[str, dict] = {}
        # ProcessKey → first_seen_time (for minimum runtime check)
        self._first_seen: dict[ProcessKey, float] = {}
        # Exes already shown overlay for (per session)
        self._seen_unknown_exes: set[str] = set()
        # exe -> the other programs of the SAME game the monitor has seen (a launcher and the program it starts: related by
        # the process tree AND the install folder). Both directions; see _related_program.
        self._unknown_related: dict[str, set[str]] = {}
        # Candidate exe (lowercased, resolved) → time.time() it last got a
        # confirmation timer scheduled (see _candidate_on_cooldown). A
        # process that never lives long enough to confirm as a game — the
        # common case for a name-only library match or the broad
        # _is_plausible_game heuristic — gets a fresh QTimer/closure every
        # single time it (re)spawns, with nothing remembered between one
        # short life and the next. A background app that respawns its own
        # helper process every few seconds paid that cost every time, for
        # no different an answer. This is deliberately a COOLDOWN, not a
        # permanent blacklist: a real game that happened to crash on its
        # first try still gets evaluated again once the window passes.
        self._candidate_last_seen: dict[str, float] = {}

        # Flag set by signal handler, checked in next poll cycle
        self._emergency_flag = False

        self._active        = False
        self._baseline_done = False
        self._ignored_cache: set[str] = set()
        self._own_exe       = self._get_own_exe()
        self._refresh_ignored_cache()
        
        # Initialize adaptive polling variables
        self._fast_poll_count = 0
        self._last_activity_time = time.time()
        
        logger.info(f"ProcessMonitor initialized, psutil available: {PSUTIL_AVAILABLE}")
        
        # Register emergency save handlers
        self._register_emergency_handlers()

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _on_monitor_cfg_changed(self, key: str, _value):
        if key in ("ignored_processes", "suppressed_overlay_apps"):
            self._refresh_ignored_cache()

    def _register_tracked_locked(self, key: ProcessKey, entry: GameEntry) -> None:
        """Track *key* as a process of *entry*, joining the game's existing
        session if one is already active (launcher/child processes of the
        same game share ONE playtime session). Caller must hold _data_lock."""
        self._tracked[key] = entry
        now = time.time()
        self._first_seen[key] = now
        sess = self._game_sessions.get(entry.id)
        if sess is None:
            self._game_sessions[entry.id] = {
                "start": now, "last_save": now, "procs": {key},
            }
        else:
            sess["procs"].add(key)

    def _get_own_exe(self) -> str:
        try:
            return str(Path(psutil.Process(_OWN_PID).exe()).resolve()).lower() if PSUTIL_AVAILABLE else ""
        except Exception:
            return sys.executable.lower()

    def _refresh_ignored_cache(self):
        """Build the ignored-process lookup from config.

        Each entry may be:
        - A full exe path (e.g. 'C:/Games/launcher.exe') -> match by resolved path
        - A bare stem (e.g. 'launcher') -> legacy, match by stem only (less safe)

        Entries saved by the UI always use full paths from suppressed_overlay_apps.
        The legacy ignored_processes list is kept for backward compatibility.
        """
        raw = get_config().get("ignored_processes", [])
        # Filter inputs are changing: cached per-process verdicts computed
        # under the OLD rules must not be replayed, and a snapshot running
        # right now must not publish its cache (see _snap_gen in _snapshot).
        self._snap_gen = getattr(self, "_snap_gen", 0) + 1
        self._snap_verdicts = {}
        self._ignored_stems: set[str] = set()   # bare stem matches (legacy)
        self._ignored_paths: set[str] = set()   # full resolved-path matches
        for entry in raw:
            e = entry.strip()
            if not e:
                continue
            # If the entry contains a path separator or looks like an absolute path,
            # treat it as a full path.
            if "/" in e or "\\" in e or os.sep in e:
                try:
                    self._ignored_paths.add(str(Path(e).resolve()).lower())
                except Exception:
                    self._ignored_stems.add(_stem(e))
            else:
                self._ignored_stems.add(_stem(e))
        # _ignored_cache (stem set) kept for backward-compat callers
        self._ignored_cache = self._ignored_stems
        # suppressed_overlay_apps precomputed for _is_system_process: raw
        # strings + resolved-lowered paths, so the per-process check is two
        # set lookups instead of resolving the whole list per process.
        suppressed = get_config().get("suppressed_overlay_apps", [])
        self._suppressed_raw = {s for s in suppressed if s}
        self._suppressed_resolved = set()
        for s_ in self._suppressed_raw:
            try:
                self._suppressed_resolved.add(str(Path(s_).resolve()).lower())
            except (OSError, RuntimeError, RecursionError):
                self._suppressed_resolved.add(s_.lower())

    def _register_emergency_handlers(self):
        """Register signal handlers for emergency save on app termination.

        Saves the previous signal handlers so they can be called after the
        emergency save completes (e.g. Qt's default SIGINT handler).
        """
        self._emergency_saved = False
        self._prev_signal_handlers: dict[int, Any] = {}
        # Register for normal exit
        atexit.register(self._emergency_save_all)

        # Register for signals only from main thread
        if threading.current_thread() is not threading.main_thread():
            return

        sigs = [signal.SIGINT, signal.SIGTERM]
        if _IS_WINDOWS and hasattr(signal, "SIGBREAK"):
            sigs.append(signal.SIGBREAK)
        elif not _IS_WINDOWS:
            if hasattr(signal, "SIGHUP"):
                sigs.append(signal.SIGHUP)
            if hasattr(signal, "SIGUSR1"):
                sigs.append(signal.SIGUSR1)

        for sig in sigs:
            prev = signal.signal(sig, self._signal_handler)
            self._prev_signal_handlers[sig] = prev

    def _signal_handler(self, signum, frame):
        """Handle system signals for emergency save.
        Sets the flag so the next poll cycle performs the save, then
        re-invokes the previous handler (e.g. Qt's SIGINT handler) so
        the application can still shut down normally."""
        self._emergency_flag = True
        # Re-invoke the previous handler so Qt (or other frameworks) can
        # perform its own shutdown logic (e.g. quit on Ctrl+C).
        prev = getattr(self, '_prev_signal_handlers', {}).get(signum)
        if callable(prev):
            prev(signum, frame)

    def _emergency_save_all(self):
        """Emergency save all running games playtime.

        Calls _flush_save directly instead of update_game (which uses Qt signals/timers).
        """
        if getattr(self, '_emergency_saved', False):
            return
        self._emergency_saved = True
        try:
            current_time = time.time()
            lib = get_library()

            # Acquire lock to safely read tracked entries. Use a longer
            # timeout during emergency: losing playtime on shutdown is the
            # very scenario this method exists to prevent.
            acquired = self._data_lock.acquire(timeout=5)
            if not acquired:
                try:
                    logger.warning(
                        "Emergency save: could not acquire data lock within 5s. "
                        "Attempting lockless snapshot of session state."
                    )
                except Exception:
                    pass
                # Best-effort lockless read: _game_sessions is a plain dict
                # mutated only under _data_lock, but at shutdown we accept
                # a torn read rather than losing everything.
                try:
                    sessions_snapshot = {
                        gid: sess["last_save"]
                        for gid, sess in self._game_sessions.items()
                    }
                except Exception:
                    sessions_snapshot = {}
                for gid, last_save in sessions_snapshot.items():
                    playtime_seconds = int(current_time - last_save)
                    if playtime_seconds > 0:
                        try:
                            entry = lib.get_by_id(gid)
                            if entry:
                                entry.playtime_seconds += playtime_seconds
                        except Exception:
                            pass
                if hasattr(lib, '_flush_save'):
                    lib._flush_save()
                return
            try:
                # One entry per GAME (not per process) so multi-process games
                # never save their pending playtime more than once.
                sessions_snapshot = {
                    gid: sess["last_save"]
                    for gid, sess in self._game_sessions.items()
                }
            finally:
                self._data_lock.release()

            # Update playtime directly and flush without Qt signals.
            # During shutdown the event loop may be torn down, so update_game()
            # (which emits signals and schedules timers) is unsafe.
            any_updated = False
            for gid, last_save in sessions_snapshot.items():
                playtime_seconds = int(current_time - last_save)
                if playtime_seconds > 0:
                    # Atomically merge playtime into the live entry to
                    # avoid overwriting concurrent updates (e.g. save
                    # path changes) with stale data.
                    # Use a timeout to avoid deadlocking during shutdown
                    # if lib._lock is already held by another thread.
                    if lib._lock.acquire(timeout=2):
                        try:
                            live = lib._games.get(gid)
                            if live is not None:
                                live.add_playtime(playtime_seconds)
                                any_updated = True
                        finally:
                            lib._lock.release()
            # Mark the saved slice as consumed so a later normal exit does
            # not add the same seconds again (emergency save can fire on a
            # stray SIGINT while the app keeps running).
            if any_updated and self._data_lock.acquire(timeout=2):
                try:
                    for gid in sessions_snapshot:
                        sess = self._game_sessions.get(gid)
                        if sess is not None:
                            sess["last_save"] = current_time
                finally:
                    self._data_lock.release()
            # Flush to disk directly (no Qt signals/timers)
            if any_updated and hasattr(lib, '_flush_save'):
                lib._flush_save()
        except Exception as e:
            # During interpreter shutdown, objects may be destroyed
            try:
                logger.error(f"Emergency save error: {e}")
            except Exception:
                pass

    # Cached system directories — built once, reused every poll cycle.
    _CACHED_SYSTEM_DIRS: tuple[str, ...] | None = None

    def _is_plausible_game(self, exe: str) -> bool:
        try:
            p = Path(exe)

            if not p.exists():
                return False
            if p.stat().st_size < _MIN_EXE_BYTES:
                return False

            # Only exclude system directories - everything else is fair game
            el = str(p).lower().replace("\\", "/")
            if ProcessMonitor._CACHED_SYSTEM_DIRS is None:
                _sys_root = os.environ.get("SYSTEMROOT", "C:\\Windows").replace("\\", "/").lower()
                _prog_files = os.environ.get("PROGRAMFILES", "C:\\Program Files").replace("\\", "/").lower()
                ProcessMonitor._CACHED_SYSTEM_DIRS = (
                    f"{_sys_root}/",
                    f"{_prog_files}/windowsapps/",
                    f"{_sys_root}/system32/",
                    f"{_sys_root}/syswow64/",
                    "/usr/lib/",
                    "/usr/bin/",
                    "/bin/",
                    "/sbin/",
                    "/lib/",
                    "/system/",
                    "/usr/libexec/",
                    # The rest of the Unix system tree. Without these, a
                    # daemon starting after SaveSync did looks exactly like
                    # a game that has just been launched: measured on a
                    # Linux run, /init was picked up as a game, live
                    # tracking ran for it, and /usr/share/icons/hicolor was
                    # offered as its save folder.
                    "/usr/sbin/",
                    "/usr/local/sbin/",
                    "/proc/",
                    "/sys/",
                    "/dev/",
                    "/run/",
                    "/etc/",
                    "/init",
                    "/lib64/",
                    "/usr/lib64/",
                    "/snap/core",
                    "/snap/snapd",
                )
            if any(el.startswith(d) for d in ProcessMonitor._CACHED_SYSTEM_DIRS):
                return False
            # An everyday application, a tool, an installer, SaveSync's own helper (see never_proposed).
            if never_proposed(str(p)):
                return False

            # If it's not in system directories and has reasonable size, it's plausible
            return True

        except (OSError, ValueError):
            return False

    def _candidate_on_cooldown(self, exe: str) -> bool:
        """True if *exe* already got a confirmation timer scheduled within
        _CANDIDATE_COOLDOWN_S — the caller should skip scheduling another
        one. Records this call's exe + timestamp either way, so the next
        (re)spawn of the same exe sees an up to date cooldown regardless of
        which branch (unverified match / plausible unknown) asked.

        Deliberately keyed on the exe path, not the pid: the whole point is
        that a NEW pid every time (the normal case for a process that keeps
        getting relaunched) must not look like a genuinely new question.
        """
        try:
            key = str(Path(exe).resolve()).lower()
        except (OSError, ValueError):
            key = exe.lower()
        now = time.time()
        last = self._candidate_last_seen.get(key)
        on_cooldown = last is not None and (now - last) < _CANDIDATE_COOLDOWN_S
        if len(self._candidate_last_seen) >= _CANDIDATE_CACHE_MAX and key not in self._candidate_last_seen:
            # Evict the stalest entry rather than let this grow without
            # bound — same tradeoff _proc_resolved_cache makes.
            oldest = min(self._candidate_last_seen, key=self._candidate_last_seen.get)
            self._candidate_last_seen.pop(oldest, None)
        self._candidate_last_seen[key] = now
        return on_cooldown

    def _snapshot(self) -> dict[ProcessKey, dict]:
        """One pass over the process table, CACHED across polls.

        The expensive parts of a full process_iter(['exe', ...]) are the
        per-process exe resolution (an OpenProcess/readlink for EVERY
        process, EVERY poll) and the filter chain behind it — measurable
        background CPU that can micro-stutter a CPU-bound game. A process
        is immutable for our purposes once seen ((pid, create_time) is its
        identity), so its verdict — {"name","exe"} or filtered-out — is
        computed ONCE and replayed from _snap_verdicts on every later
        poll; the steady-state poll fetches only pid/name/create_time
        (cheap fields) and does dict lookups. Dead processes drop out of
        the cache automatically (it is rebuilt from live keys each pass).
        """
        result: dict[ProcessKey, dict] = {}
        if not PSUTIL_AVAILABLE:
            return result
        gen = self._snap_gen
        cache = self._snap_verdicts
        # The programs of the library are followed whatever their name (see _library_programs). When they changed - a
        # game added, its program changed - the verdicts cached under the old ones are not replayed: a program the
        # player has just added may be running already, filtered out by its name.
        lib_stems, lib_paths, lib_changed = self._library_programs()
        if lib_changed:
            cache = {}
        fresh: dict[ProcessKey, Optional[dict]] = {}
        try:
            for proc in psutil.process_iter(["pid", "name", "create_time"]):
                try:
                    pid = proc.info["pid"]
                    if pid == _OWN_PID:
                        continue
                    key = (pid, round(proc.info.get("create_time", 0.0), 1))
                    if key in cache:
                        verdict = cache[key]
                        fresh[key] = verdict
                        if verdict is not None:
                            result[key] = verdict
                        continue

                    # New process: run the full (expensive) pipeline once.
                    name = (proc.info.get("name") or "").strip()
                    verdict = None
                    retry = False
                    if name and not (_IS_WINDOWS
                                     and not name.lower().endswith(".exe")):
                        # Cheap stem-level rejection BEFORE the exe fetch - not for a name a program of the library
                        # carries (whether it IS that program is told by its path, below), unless the player
                        # ignored that name: what they left out stays out.
                        s = _stem(name)
                        if ((s in lib_stems and not _stem_ignored(s, self._ignored_cache))
                                or not _process_stem_ignored(s, self._ignored_cache)):
                            try:
                                exe = (proc.exe() or "").strip()
                            except (psutil.AccessDenied, psutil.ZombieProcess):
                                exe = ""   # unreadable → cached as filtered-out
                            if exe and not _IS_WINDOWS:
                                from core.resolvers import is_wine_loader, wine_program_path
                                if is_wine_loader(exe):
                                    # A Windows program under Wine/Proton: the OS names its LOADER. The program is what matters, and when
                                    # it cannot be told the process is left out - the loader's path matched to a game registers that path
                                    # as the game's executable.
                                    exe = wine_program_path(proc)
                                    if not exe:
                                        # Its loader may not have written the program's command line yet; the verdict is cached for good,
                                        # so a process that is only starting is looked at again on the next polls (a few, not forever).
                                        tries = self._wine_unresolved.get(key, 0) + 1
                                        if len(self._wine_unresolved) > 256:
                                            self._wine_unresolved.clear()
                                        self._wine_unresolved[key] = tries
                                        retry = tries < 6
                            # Only skip known system processes — never skip
                            # unknown ones. A program of the library (the very file the player added) is followed
                            # whatever SaveSync's own lists say - they are there to keep things from being PROPOSED -
                            # but never against the player's: one they ignored (used through SaveSync as a launcher
                            # only, say) stays ignored.
                            if exe and ((self._is_library_program(exe, lib_paths)
                                         and not self._ignored_by_player(name, exe))
                                        or not self._is_system_process(name, exe)):
                                verdict = {"name": name, "exe": exe}
                    if not retry:
                        fresh[key] = verdict
                    if verdict is not None:
                        result[key] = verdict
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
        except Exception as e:
            logger.debug(f"Snapshot error: {e}")
        # A config refresh mid-snapshot changed the filter inputs: drop
        # this pass's cache (verdicts may be stale) but keep the result —
        # the next poll rebuilds cleanly.
        if gen == self._snap_gen:
            self._snap_verdicts = fresh
        return result

    def _is_system_process(self, name: str, exe: str) -> bool:
        """Check if process is a known system process (not game).

        Runs per PROCESS per POLL on the GUI thread, so everything here is
        precomputed: the suppressed_overlay_apps set (raw + resolved) is
        built once in _refresh_ignored_cache (re-run on config change) and
        the process exe resolve goes through the cross-poll cache — the old
        version resolved every suppressed entry against every process on
        every poll.
        """
        s = _stem(name)
        if _process_stem_ignored(s, self._ignored_cache):
            return True
        if not exe:
            return False
        if not _IS_WINDOWS and _is_wine_helper(exe):
            return True
        if exe in self._suppressed_raw:
            return True
        resolved_exe = self._resolve_proc_exe(exe)
        if resolved_exe in getattr(self, "_ignored_paths", ()):
            return True
        if resolved_exe in self._suppressed_resolved:
            return True
        return resolved_exe == self._own_exe

    def _related_program(self, pid: int, exe: str):
        """(exe, entry) of another program of the same game as the process (*pid*, *exe*), or ("", None).

        Another program of the same game is one that is ALREADY announced as an unknown game or tracked as a game of the
        library, is an ancestor or a descendant of this process in the process tree (checked by process id and creation
        time, so a reused id cannot pass for a parent), and lives in the same install folder or below it. Both conditions are
        needed: the tree alone would join a game to the launcher that merely started it (Steam, a shell), the folder alone
        would join two programs that happen to sit side by side. *entry* is the library game when the relative is a tracked
        one, so the caller can join this process to its session."""
        if not PSUTIL_AVAILABLE or not exe:
            return "", None
        from core.exe_stems import in_install_tree
        with self._data_lock:
            seen = set(self._seen_unknown_exes)
            running = list(self._running.items())
            tracked = dict(self._tracked)
        exe_by_pid = {k[0]: (k[1], (info or {}).get("exe", "")) for k, info in running}

        def known(rel_pid: int):
            """(exe, entry) when the process rel_pid is a relative worth naming, checked against its creation time."""
            created, rel_exe = exe_by_pid.get(rel_pid, (None, ""))
            if not rel_exe or rel_exe == exe:
                return None
            try:
                if created is not None and abs(psutil.Process(rel_pid).create_time() - float(created)) > 2.0:
                    return None                                       # that id belongs to another process now
            except (psutil.NoSuchProcess, psutil.AccessDenied, ValueError, TypeError):
                return None
            entry = next((e for (p, _c), e in tracked.items() if p == rel_pid and e is not None), None)
            if entry is None and rel_exe not in seen:
                return None
            return rel_exe, entry

        try:
            me = psutil.Process(pid)
            proc = me
            for _ in range(6):                                            # ancestors (bounded)
                parent = proc.parent()
                if parent is None:
                    break
                hit = known(parent.pid)
                if hit and in_install_tree(hit[0], exe):
                    return hit
                proc = parent
            for child in me.children(recursive=True):                      # descendants
                hit = known(child.pid)
                if hit and in_install_tree(exe, hit[0]):
                    return hit
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
        return "", None

    def related_programs(self, exe_path: str) -> set:
        """The other programs of the same game the monitor has seen (see _related_program), transitively; empty when none."""
        with self._data_lock:
            graph = {k: set(v) for k, v in self._unknown_related.items()}
        out, todo = set(), [exe_path]
        while todo:
            cur = todo.pop()
            for nxt in graph.get(cur, ()):
                if nxt != exe_path and nxt not in out:
                    out.add(nxt)
                    todo.append(nxt)
        return out

    def _note_related(self, a: str, b: str) -> None:
        with self._data_lock:
            self._unknown_related.setdefault(a, set()).add(b)
            self._unknown_related.setdefault(b, set()).add(a)

    def _prune_wrapper_versions(self, game_id: str, pid: int) -> None:
        """A program the card lists as another VERSION of the game that is in fact its wrapper: the launcher the running game was started by, or the game that the
        running launcher started - found in the process tree of the process now confirmed (*pid*), in the same install as it. Taken off the card: at that
        point one program is running, and only one belongs on it. The tree is what tells it from a 32-bit and a 64-bit build in one folder, which never run
        one under the other and stay versions."""
        if not PSUTIL_AVAILABLE:
            return
        try:
            entry = get_library().get_by_id(game_id)
            if entry is None or not entry.exe_path_versions:
                return
            from core.exe_stems import in_install_tree
            me = psutil.Process(pid)
            mine = me.exe()
            relatives = {}
            for p in list(me.parents())[:6] + list(me.children(recursive=True)):
                try:
                    relatives[os.path.normcase(p.exe())] = p.exe()
                except (psutil.Error, OSError):
                    continue
            drop = []
            for v in entry.exe_path_versions:
                key = os.path.normcase(str(v))
                if key in relatives and key != os.path.normcase(mine) and (in_install_tree(relatives[key], mine) or in_install_tree(mine, relatives[key])):
                    drop.append(v)
            if drop:
                for v in drop:
                    entry.remove_exe_version(v)
                get_library().update_game(entry)
                logger.info(f"{entry.name!r}: {len(drop)} program(s) of its process tree were listed as versions - taken off the card (a wrapper is not a version)")
        except (psutil.Error, OSError, ValueError):
            pass

    def _has_tracked_ancestor(self, pid: int, game_id: str) -> bool:
        """True if any ancestor (parent, grandparent, ...) of *pid* is
        already being tracked in self._tracked for the SAME *game_id*.

        Used to decide whether to emit game_launched for a process that
        just matched a library entry: many games run through a launcher
        first (Steam, a game's own updater, etc.) before spawning the real
        game executable as a child process. Both can independently match
        the same library entry — the launcher typically via _find_entry's
        exact exe_path (if the library recorded the launcher itself,
        which is usually necessary for the "▶ Play" button to actually
        work later) and the real game exe via its own match. Emitting
        game_launched for BOTH means every subscriber (watcher, in-game
        backup timer, live tracking, the tracking overlay) runs twice for
        what is, from the player's side, a single session.

        The fix keeps the FIRST (parent) emission — not the child's — as
        the authoritative one: the parent is what "▶ Play" relies on to
        correctly (re)launch the game later (a launcher's own exe_path,
        not its child's, since the child is usually not directly
        launchable on its own — it depends on the launcher for DRM checks,
        overlay injection, environment setup, etc.), and a game with NO
        launcher at all (a single standalone exe) is unaffected either way
        since it has no ancestor to find here. When a child DOES later
        appear for the same game, this lets that existing (parent-rooted)
        session keep covering it instead of starting a redundant second,
        duplicate one.
        """
        if not PSUTIL_AVAILABLE:
            return False
        try:
            proc = psutil.Process(pid)
            for _ in range(6):   # bounded walk — avoid any pathological loop
                parent = proc.parent()
                if parent is None:
                    return False
                with self._data_lock:
                    for (tracked_pid, _ct), tracked_entry in self._tracked.items():
                        if tracked_pid == parent.pid and tracked_entry is not None \
                                and tracked_entry.id == game_id:
                            return True
                proc = parent
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
        return False

    # ── Library lookup (exact exe match first, then fuzzy) ───────────────────

    # ── Fast process→entry matching ─────────────────────────────────────
    # The poll runs on the GUI thread and used to re-resolve EVERY library
    # exe path for EVERY running process (N_proc × N_games filesystem
    # resolves): the first poll froze the UI for seconds right when the
    # user is waiting for the online/offline status. The lookups below are
    # built ONCE per library change, and each (name, exe) pair is answered
    # from a per-process cache after its first evaluation — same matching
    # semantics (exact path → resolved path → exact stem with path
    # disambiguation → ≤2-char substring stem), collapsed to dict work.

    def _invalidate_entry_lookup(self, *_args):
        self._exe_lookup = None
        self._stem_lookup = None
        self._name_lookup = None
        self._lib_programs = None           # (rebuilt by the next poll: see _library_programs)
        self._proc_match_cache.clear()

    def _library_programs(self) -> tuple:
        """(stems, paths, changed): the programs of the library - each game's own and the other versions it has run
        from - by name (stem, lowered) and by path (as written and resolved, lowered). A player who added a program
        to the library wants it followed, even one whose name SaveSync's lists leave out (a crash handler, a
        browser, a tool): those lists keep things from being PROPOSED, and are no reason to ignore what was chosen
        by hand. The player's own exclusions still win (_ignored_by_player).
        *changed*: they are not the ones the previous poll had (the cached verdicts must be made again)."""
        progs = getattr(self, "_lib_programs", None)
        if progs is not None:
            return progs[0], progs[1], False
        stems: set = set()
        paths: set = set()
        try:
            for g in get_library().all_games():
                for p in [g.exe_path, *((g.exe_path_versions or {}).keys())]:
                    if not p:
                        continue
                    stems.add(_stem(Path(p).name))
                    paths.add(p.lower())
                    try:
                        paths.add(str(Path(p).resolve()).lower())
                    except (OSError, ValueError, RuntimeError):
                        pass
        except Exception:
            logger.debug("library programs not read", exc_info=True)
        prev = getattr(self, "_lib_programs_prev", None)
        changed = prev is not None and prev != (stems, paths)
        self._lib_programs = self._lib_programs_prev = (stems, paths)
        return stems, paths, changed

    def _ignored_by_player(self, name: str, exe: str) -> bool:
        """The player's own exclusions, as _is_system_process reads them: the ignored processes (by name or path) and
        the programs told "don't show again". Unlike SaveSync's built-in lists, these win over the library."""
        if _stem_ignored(_stem(name), self._ignored_cache):
            return True
        if not exe:
            return False
        if exe in self._suppressed_raw:
            return True
        resolved = self._resolve_proc_exe(exe)
        return resolved in getattr(self, "_ignored_paths", ()) or resolved in self._suppressed_resolved

    def _is_library_program(self, exe: str, lib_paths=None) -> bool:
        """*exe* is the very file of a program of the library (see _library_programs)."""
        if not exe:
            return False
        if lib_paths is None:
            lib_paths = self._library_programs()[1]
        return exe.lower() in lib_paths or self._resolve_proc_exe(exe) in lib_paths

    def prune_caches(self):
        """Invalidate the library-derived lookup tables.

        Deliberately does NOT touch _snap_verdicts or _proc_resolved_cache.
        Both are already self-bounding: _snap_verdicts is rebuilt from
        live process keys on every single poll — a still-running process's
        verdict is never stale and needs no re-deriving, and a dead one's
        entry is dropped for free, automatically, the moment it stops
        appearing in psutil.process_iter() (see _snapshot()'s docstring).
        _proc_resolved_cache caps itself at 512 entries on its own.
        Wiping either here reclaimed no memory a single poll cycle
        wouldn't already reclaim by itself, but DID force every
        still-running process on the machine through the full expensive
        exe-resolution pipeline again on the very next poll — paid right
        as a game launches, since this runs from trim_process_memory
        (full=True), which fires unconditionally at game launch.
        """
        with self._data_lock:
            self._invalidate_entry_lookup()
            self._snap_gen = getattr(self, "_snap_gen", 0) + 1

    def _build_entry_lookup(self):
        from core.resolvers import fuzzy_slug as _slug
        from core.constants import version_insensitive_slug
        exe_lookup: dict[str, str] = {}      # lowered / resolved path → id
        stem_lookup: dict[str, list] = {}    # slug(stem) → [(id, resolved)]
        name_lookup: dict[str, list] = {}    # version_insensitive_slug(name) → [id, ...]
        for g in get_library().all_games():
            name_slug = version_insensitive_slug(g.name)
            if name_slug:
                # A list, not a single id — two entries can share the exact
                # same name on purpose (the "different game" split keeps the
                # original title), so the second one must stay reachable
                # here too rather than being silently shadowed by the first.
                name_lookup.setdefault(name_slug, []).append(g.id)
            if not g.exe_path:
                continue
            exe_lookup.setdefault(g.exe_path.lower(), g.id)
            try:
                real = str(Path(g.exe_path).resolve())
            except OSError:
                real = g.exe_path
            resolved = real.lower()
            exe_lookup.setdefault(resolved, g.id)
            stem = _slug(Path(g.exe_path).stem)
            if stem:
                # (as written, not lowercased: is_different_program asks the disk whether it exists, and on a case-sensitive one a
                # lowercased path never does - so two games sharing an exe name could not be told apart)
                stem_lookup.setdefault(stem, []).append((g.id, real))
        self._exe_lookup = exe_lookup
        self._stem_lookup = stem_lookup
        self._name_lookup = name_lookup

    def _resolve_proc_exe(self, exe: str) -> str:
        cached = self._proc_resolved_cache.get(exe)
        if cached is None:
            try:
                cached = str(Path(exe).resolve()).lower()
            except OSError:
                cached = exe.lower()
            if len(self._proc_resolved_cache) > 512:
                self._proc_resolved_cache.clear()
            self._proc_resolved_cache[exe] = cached
        return cached

    @staticmethod
    def _proc_match_key(name: str) -> str:
        """Key for the confirmed/rejected stores: the process filename. The
        path is precisely what's missing in these cases, so it can't be used."""
        return Path(name or "").name.lower()

    @staticmethod
    def _match_confirmed(proc_name: str, game_id: str) -> bool:
        """User already said "yes, that process IS this game"."""
        return get_config().get("confirmed_process_matches", {}).get(proc_name) == game_id

    @staticmethod
    def _match_rejected(proc_name: str, game_id: str) -> bool:
        """User already said "no, that process is NOT this game". Stored per
        (process, game) pair on purpose: rejecting launcher.exe as Alpha must
        not stop it from ever matching Beta."""
        return game_id in (get_config().get("rejected_process_matches", {}).get(proc_name) or [])

    def _find_entry(self, name: str, exe: str) -> Optional[GameEntry]:
        """The matched entry, regardless of how confidently it was matched."""
        return self._match_process(name, exe)[0]

    def _match_process(self, name: str, exe: str) -> tuple[Optional[GameEntry], bool]:
        """Match a running process to a library entry.

        Returns ``(entry, verified)``. *verified* is False when the match
        rests on the process NAME alone because the process's own path was
        unreadable — typically an elevated game, where psutil raises
        AccessDenied on proc.exe(). A name is not an identity (plenty of
        games ship launcher.exe), so an unverified match must NOT be acted
        on silently: callers ask the user instead, and the answer is
        remembered so the question is asked once per process name.
        """
        from core.resolvers import fuzzy_slug as _slug
        lib = get_library()
        cache_key = (name.lower(), exe.lower())
        cached = self._proc_match_cache.get(cache_key)
        if cached is not None:
            gid, verified = cached
            return (lib.get_by_id(gid) if gid else None), verified
        if (self._exe_lookup is None or self._stem_lookup is None
                or self._name_lookup is None):
            self._build_entry_lookup()

        def _remember(gid, verified: bool = True):
            if len(self._proc_match_cache) > 1024:
                self._proc_match_cache.clear()
            self._proc_match_cache[cache_key] = (gid, verified)
            return (lib.get_by_id(gid) if gid else None), verified

        # 1-2) Exact / resolved exe path — the path IS the proof.
        gid = self._exe_lookup.get(exe.lower())
        if gid is None:
            gid = self._exe_lookup.get(self._resolve_proc_exe(exe))
        if gid is not None:
            return _remember(gid)

        # 3) Stem matching, only for stems long enough to be meaningful
        s = _stem(name)
        if len(s) >= 4:
            from core.resolvers import is_different_program
            pname = _slug(Path(name).stem)
            exe_resolved = self._resolve_proc_exe(exe) if exe else ""
            # No readable process path → nothing can contradict a name match,
            # and nothing can confirm it either.
            has_path_evidence = bool(exe_resolved)
            proc_key = self._proc_match_key(name)

            def _consider(gid_c: str, g_resolved: str):
                """(entry, verified) for a candidate, or None to skip it."""
                if is_different_program(g_resolved, exe_resolved):
                    return None
                if not has_path_evidence:
                    if self._match_rejected(proc_key, gid_c):
                        return None
                    return _remember(gid_c, self._match_confirmed(proc_key, gid_c))
                if (g_resolved and exe_resolved
                        and g_resolved.casefold() != exe_resolved.casefold()):
                    # is_different_program() only let this through because
                    # the STORED path no longer exists — a moved/reinstalled
                    # game, not a different one. Tracking proceeds on the
                    # stem match either way; this just decides whether to
                    # also raise the "how should this be tracked" prompt.
                    self._maybe_signal_path_changed(gid_c, exe_resolved)
                return _remember(gid_c, True)

            # Exact stem — same stem but a DIFFERENT (still existing) path
            # means a different game, so skip those.
            for gid_c, g_resolved in self._stem_lookup.get(pname, []):
                hit = _consider(gid_c, g_resolved)
                if hit is not None:
                    return hit
            # Substring stem with ≤2 chars of difference. The SAME path rule
            # applies here — without it this loop silently handed back the
            # very candidates the exact-stem loop had just rejected:
            # _stem_lookup is keyed by stem, so `pname` also matches itself
            # here (length difference 0) and cands[0] is that same
            # different-path game. A second game's launcher.exe was being
            # attributed to the first one, backups included.
            for stem, cands in self._stem_lookup.items():
                if not stem or not pname:
                    continue
                shorter, longer = ((stem, pname) if len(stem) <= len(pname)
                                   else (pname, stem))
                if shorter in longer and (len(longer) - len(shorter)) <= 2:
                    for gid_c, g_resolved in cands:
                        hit = _consider(gid_c, g_resolved)
                        if hit is not None:
                            return hit

        # 4) Derived display name, folder-walked from the resolved exe path
        # the same way Add Game itself derives one, matched against a
        # known game's own name. The last resort, and deliberately outside
        # the stem-length gate above (tier 3 never even runs for a stem
        # this short) — exists specifically for a game whose packaging
        # changes its MAIN EXECUTABLE NAME between versions, confirmed
        # real: an NW.js game shipped a project-named exe in one release
        # and the framework's own generic "nw.exe" (stem length 2) in the
        # next, so no stem rule, however slack, could ever bridge them —
        # there is nothing in common to be slack ABOUT.
        #
        # Treated exactly like tier 3's own path-changed case, not the
        # separate "name only, path unreadable" unverified flow: the path
        # IS readable here, it just shares nothing with what's on record,
        # which is tier 3's "stem match, different path" shape, not its
        # "no path evidence at all" one. game_path_changed's own overlay
        # (add this version / overwrite / split into a new entry) is
        # exactly the right question for a title-only match too — a
        # second, separate confirmation on top of it would just be
        # friction for something that, in practice, is rare (two
        # unrelated games sharing an exact title).
        exe_resolved = self._resolve_proc_exe(exe) if exe else ""
        if exe_resolved:
            from core.save_detector import derive_display_name
            from core.constants import version_insensitive_slug, names_probably_same_game
            derived = derive_display_name(exe_resolved)
            derived_slug = version_insensitive_slug(derived)
            if len(derived_slug) >= 4:
                slug_hits = (self._name_lookup.get(derived_slug) or []) if self._name_lookup else []
                gid_c = slug_hits[0] if slug_hits else None
                alt_ids: list = list(slug_hits[1:])
                if gid_c is None:
                    # Exact slug missed — a title that GREW between
                    # releases shares no slug with its own earlier self at
                    # all, so the fast dict lookup above can't catch it; a
                    # linear scan here is fine; this tier only ever runs
                    # once per unique (name, exe) pair, cached from then
                    # on. More than one library entry can share the same
                    # common name (not unusual with long-running series) —
                    # every match past the first is kept as an alternate
                    # instead of discarded, so the overlay can still offer
                    # it even though the first one found is what gets
                    # auto-tracked by default.
                    for g in lib.all_games():
                        if names_probably_same_game(g.name, derived):
                            if gid_c is None:
                                gid_c = g.id
                            else:
                                alt_ids.append(g.id)
                if gid_c is not None:
                    self._maybe_signal_path_changed(gid_c, exe_resolved, alt_ids)
                    return _remember(gid_c, True)
        return _remember(None)

    def _maybe_signal_path_changed(self, game_id: str, new_exe_path: str,
                                    alt_ids=()):
        """Raise game_path_changed for (*game_id*, *new_exe_path*) once, and
        only when that path isn't already known (primary or a registered
        version) — an already-answered or already-tracked path stays quiet
        on every subsequent poll.

        Nothing is registered here, and nothing is asked yet: the process is
        tracked as the game as it arrives (the caller returns the match), and
        whether it is ANOTHER path is decided when the process is confirmed
        (_settle_path_change), where its tree can be read. Even then the path
        is not added by itself: the question is raised, and the answer files
        it (ui.main_window's _apply_path_add_version / _apply_path_overwrite /
        _apply_path_new_game). Unanswered, nothing is added.

        *alt_ids* are OTHER library entries whose name also matched — the
        auto-tracked *game_id* is only the first one found, not necessarily
        the right one when a common name is shared by more than one entry
        in the library. Passed through untouched so the overlay can offer
        them as "it's actually this one" corrections alongside its usual
        choices.
        """
        entry = get_library().get_by_id(game_id)
        if entry is None:
            return
        # An Unreal game's launcher stub and its packaged binary are one program started through a wrapper, not a game found at another path: nothing to register
        # and nothing to ask. The process is still tracked as the game (the caller returns the match). Two builds in one folder (32-bit and 64-bit) are not this:
        # either one runs alone, and each is a version.
        from core.exe_stems import is_unreal_wrapper_pair
        if entry.exe_path and is_unreal_wrapper_pair(entry.exe_path, new_exe_path):
            return
        key = (game_id, new_exe_path.casefold())
        if key in self._path_changed_prompted:
            return
        known = {p.casefold() for p in (entry.exe_path_versions or {}).keys()}
        if entry.exe_path:
            known.add(entry.exe_path.casefold())
        if new_exe_path.casefold() in known:
            return
        # Not decided here: a launcher that comes up before the game it starts has no child to be recognised by yet. It is decided when the process is
        # confirmed (_settle_path_change), the moment every other prompt waits for as well; the process is tracked as the game all the while.
        self._pending_path_changes[key] = tuple(alt_ids)

    def _settle_path_change(self, game_id: str, exe: str, pid: int) -> None:
        """Decide a pending "this game runs from another path" now that the process *pid* is confirmed and its tree can be read: the wrapper of the game (the
        program that started it, or one it started, in the same install) is not asked about; a program that runs alone is a different location of the game, and the
        question is raised. It is NOT added: the process is already tracked as it arrives, and the path is filed only by the answer."""
        # (the key is lowercased - that is how the lookups are keyed; what is REGISTERED is the path as it is on disk, which on a case-sensitive one is the only
        # spelling that exists)
        folded = self._resolve_proc_exe(exe) if exe else ""
        try:
            new_exe_path = str(Path(exe).resolve()) if exe else ""
        except OSError:
            new_exe_path = exe or ""
        key = (game_id, folded.casefold())
        alt_ids = self._pending_path_changes.pop(key, None)
        if alt_ids is None or not new_exe_path or key in self._path_changed_prompted:
            return
        entry = get_library().get_by_id(game_id)
        if entry is None:
            return
        if self._is_wrapper_of(entry, new_exe_path, pid):
            logger.info(f"{entry.name!r}: {new_exe_path} is the wrapper of the game (its launcher or what it starts), not another path - not registered")
            return
        self._path_changed_prompted.add(key)
        self.game_path_changed.emit(entry, new_exe_path, list(alt_ids))

    def _is_wrapper_of(self, entry, exe_path: str, pid: int) -> bool:
        """True when the running process *pid* (of *exe_path*) has, among its parents or descendants, a program the card already holds (its main one or a
        version) from the same install - the launcher above the game, or the game below the launcher."""
        if not PSUTIL_AVAILABLE or not pid:
            return False
        try:
            from core.exe_stems import in_install_tree
            held = {os.path.normcase(str(p)) for p in [entry.exe_path, *(entry.exe_path_versions or {})] if p}
            me = psutil.Process(pid)
            for rel in list(me.parents())[:6] + list(me.children(recursive=True)):
                try:
                    rexe = rel.exe()
                except (psutil.Error, OSError):
                    continue
                if (os.path.normcase(rexe) in held and os.path.normcase(rexe) != os.path.normcase(exe_path)
                        and (in_install_tree(rexe, exe_path) or in_install_tree(exe_path, rexe))):
                    return True
        except (psutil.Error, OSError, ValueError):
            pass
        return False

    def _prompt_unverified_match(self, entry: GameEntry, proc_name: str,
                                 proc_key: Optional[tuple] = None):
        """Ask the user whether this name-only match is really that game.

        Asked once per (process, game) per session; the answer is persisted,
        so in practice it is once, ever. Until it comes, the process stays
        untracked — attributing another game's saves to this entry is a worse
        outcome than missing a session.
        """
        name_key = self._proc_match_key(proc_name)
        pair = (name_key, entry.id)
        if pair in self._unverified_prompted:
            return
        self._unverified_prompted.add(pair)
        if proc_key is not None:
            with self._data_lock:
                self._unverified_pending[proc_key] = pair
        logger.info(
            f"Unverified match: process {proc_name!r} looks like {entry.name} "
            f"but its path is unreadable — not tracking until confirmed")
        self.game_match_unverified.emit(entry, Path(proc_name or "").name)

    def _prompt_unverified_after_runtime(self, entry: GameEntry, name: str, key: tuple):
        """Defer the prompt by the same runtime threshold every other launch
        notification respects, so a short-lived updater/installer that happens
        to share a game's executable name never raises the question."""
        game_id = entry.id

        def _check():
            try:
                if time.time() - psutil.Process(key[0]).create_time() < _MIN_RUNTIME_SECONDS:
                    return
            except Exception:
                return          # already gone — nothing to ask about
            fresh = get_library().get_by_id(game_id)
            if fresh is not None:
                self._prompt_unverified_match(fresh, name, key)

        QTimer.singleShot(_runtime_check_delay_ms(key[0]), _check)

    def confirm_unverified_match(self, proc_name: str, game_id: str, accept: bool):
        """Record the user's answer to an unverified-match prompt.

        On accept the live process is attached straight away — persisting the
        mapping without doing that would leave the running session untracked,
        which reads as the confirmation having done nothing.
        """
        config = get_config()
        key = self._proc_match_key(proc_name)
        if not key or not game_id:
            return
        if accept:
            store = dict(config.get("confirmed_process_matches", {}))
            store[key] = game_id
            config.set("confirmed_process_matches", store)
        else:
            store = {k: list(v) for k, v in config.get("rejected_process_matches", {}).items()}
            ids = store.setdefault(key, [])
            if game_id not in ids:
                ids.append(game_id)
            config.set("rejected_process_matches", store)
        # The verdict is cached alongside the match — drop it so the next
        # lookup reflects the answer.
        self._proc_match_cache.clear()
        logger.info(f"Unverified match for {key}: user said "
                    f"{'YES' if accept else 'NO'} to game {game_id}")
        if accept:
            self._attach_confirmed_match(key, game_id)

    def _attach_confirmed_match(self, proc_key: str, game_id: str):
        """Start tracking every still-running process the user just confirmed."""
        entry = get_library().get_by_id(game_id)
        if entry is None:
            return
        with self._data_lock:
            candidates = [
                (key, info) for key, info in self._running.items()
                if self._proc_match_key(info.get("name", "")) == proc_key
                and self._tracked.get(key) is None
            ]
            for key, _info in candidates:
                self._unverified_pending.pop(key, None)
        # _running is only as fresh as the last poll, so a process that died
        # in between is still listed — attaching it would start a session for
        # a pid that no longer exists.
        candidates = [(k, i) for k, i in candidates
                      if not PSUTIL_AVAILABLE or psutil.pid_exists(k[0])]
        for key, _info in candidates:
            entry.mark_played()
            get_library().update_game(entry)
            with self._data_lock:
                self._register_tracked_locked(key, entry)
            if not self._has_tracked_ancestor(key[0], entry.id):
                self.game_launched.emit(entry, entry.exe_path or "")
                logger.info(f"Confirmed match attached: {entry.name} (pid={key[0]})")

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    def start(self):
        if not PSUTIL_AVAILABLE:
            logger.warning("Process monitoring unavailable (psutil missing)")
            return
        logger.info("Starting process monitor...")
        self._refresh_ignored_cache()
        # Use adaptive polling: start fast, then slow down if no activity
        self._fast_poll_count = 0
        self._last_activity_time = time.time()
        interval = 500  # Start with 500ms for fast detection
        self._timer.start(interval)
        self._watchdog.setInterval(_watchdog_interval_ms())
        self._watchdog_last = time.time()       # (a monitor started late is not a resume)
        self._watchdog.start()
        # The URL a game is started with lives a fraction of a second, in a program the poll above would never meet (see core.launch_urls)
        from core import launch_urls
        launch_urls.start()
        self._active = True
        logger.info(f"Process monitor started ({interval}ms interval with adaptive polling)")

    def _get_adaptive_interval(self) -> int:
        """Get adaptive polling interval based on recent activity.

        Two multipliers, both ON TOP of the user's process_poll_interval,
        never replacing it — that is a visible 1-60s setting and a silent
        override would make it look broken:

        - the machine's capability tier, so a weak PC spends less CPU on
          polling than a fast one (shared with the memory sweeps and the
          save-editor idle release, see core.concurrency);
        - recent activity, unchanged below.
        """
        from core.concurrency import process_poll_multiplier
        base = int(get_config().get("process_poll_interval", 1) * 1000
                   * process_poll_multiplier())

        # IN-GAME: a tracked game is running — the CPU belongs to it. Fast
        # polling exists to catch launches quickly; with a session already
        # active the scan only needs to notice the exit (and the rare
        # second game), so poll gently. Combined with the _snapshot verdict
        # cache this keeps the background cost negligible for CPU-bound
        # games; exit detection is delayed by a few seconds at most.
        with self._data_lock:
            in_game = bool(self._tracked)
        if in_game:
            return base * 4

        current_time = time.time()
        time_since_activity = current_time - self._last_activity_time

        # Fast polling (1x base) for first 30 seconds after recent activity
        if time_since_activity < 30:
            return base
        # Medium polling (2x base) for moderate activity
        elif time_since_activity < 120:
            return base * 2
        # Slow polling (4x base) when idle
        else:
            return base * 4

    def _update_polling_interval(self):
        """Update timer interval based on activity"""
        if self._active:
            new_interval = self._get_adaptive_interval()
            current_interval = self._timer.interval()
            if new_interval != current_interval:
                self._timer.setInterval(new_interval)
                logger.info(f"Adaptive polling interval changed to {new_interval}ms")

    def stop(self):
        self._timer.stop()
        self._watchdog.stop()
        try:
            from core import launch_urls
            launch_urls.stop()
        except Exception:
            pass
        self._active = False

    def restart_with_new_interval(self):
        if self._active:
            # The watchdog is derived from the same setting, so it moves with
            # it — otherwise changing "Process scan interval" would leave the
            # cheaper timer still running at the old rate.
            self._watchdog.setInterval(_watchdog_interval_ms())
            self._timer.stop()
            self._refresh_ignored_cache()
            # Reset adaptive polling so it recalculates from current activity
            self._fast_poll_count = 0
            self._last_activity_time = time.time()
            interval = self._get_adaptive_interval()
            self._timer.start(interval)

    def _tracked_watchdog(self):
        """Notice a tracked game exiting NOW, not at the next throttled poll.

        The main poll is deliberately slowed to base*4 during a session:
        it walks the entire process table and resolves executables, and that
        CPU belongs to the game. The consequence was that the one event that
        matters most during a session — the game closing — waited out that
        whole interval before anything downstream (final backup, save scan,
        restoring the window from the tray) even started.

        This costs nothing to do properly, because the tracked processes are
        already known by pid: asking the OS whether a pid still exists is a
        single syscall per tracked process, a couple of them per tick, versus
        hundreds of process inspections. When one is gone the real poll is
        armed for the next event-loop turn and does the authoritative work —
        session accounting, signals, cleanup — exactly as it always did.

        A recycled pid can only make this MISS an early trigger (the normal
        poll still catches it a moment later), never fabricate an exit: this
        method decides nothing on its own, it only asks the poll to run.
        """
        if not (self._active and PSUTIL_AVAILABLE):
            return
        # Before the early return below: it is exactly when nothing is tracked
        # (nobody is playing, the unknown-game watch is all there is) that a
        # lost poll goes unnoticed.
        self._check_resume()
        with self._data_lock:
            pids = {key[0] for key in self._tracked}
        if not pids:
            return
        for pid in pids:
            try:
                alive = psutil.pid_exists(pid)
            except Exception:
                continue        # unreadable — leave it to the real poll
            if not alive:
                logger.debug(
                    f"Watchdog: tracked pid {pid} is gone — polling immediately")
                self.nudge()
                return

    def _check_resume(self) -> bool:
        """Notice that the system slept (or the app stood still) since the last
        tick, and get polling going again. True when it did.

        Everything that was in the air when the clock stopped is suspect: a
        process snapshot half-made, the timers' own bookkeeping, what the
        process table looked like. The snapshot is given up on (its late answer
        is ignored) and a fresh poll is asked for at once, instead of waiting
        out an interval and a stuck-snapshot timeout.
        """
        now = time.time()
        gap = now - self._watchdog_last
        self._watchdog_last = now
        expected = self._watchdog.interval() / 1000.0
        if gap <= max(_RESUME_GAP_S, expected * 6):
            return False
        logger.info(f"Process monitor: no tick for {gap:.0f}s — the system slept, "
                    "re-arming the poll")
        self._abandon_snapshot()
        # The poll timer is restarted rather than trusted: whatever it was
        # waiting for was measured on a clock that stopped.
        self._timer.start(self._get_adaptive_interval())
        self.nudge()
        return True

    def _abandon_snapshot(self) -> None:
        """Stop waiting for the snapshot in flight. If it ever answers, the
        answer is for a world that no longer exists and is dropped."""
        self._snapshot_epoch += 1
        self._snapshot_in_flight = False

    def nudge(self):
        """Poll on the next event-loop turn, and treat now as fresh activity.

        For the moments the app already KNOWS something happened and should
        not have to rediscover it on a timer: the user pressing Play, a
        tracked process vanishing. Without this, launching a game from
        SaveSync after a quiet spell waited out the idle interval (base*4)
        before the process was even looked for, and only then started the
        runtime threshold — the delay was self-inflicted, not inherent.
        """
        if not self._active:
            return
        self._last_activity_time = time.time()
        # A ONE-OFF poll, deliberately not self._timer.start(0).
        #
        # _timer repeats, and _poll returns early whenever a snapshot is
        # already in flight — without ever reaching _update_polling_interval,
        # which is what would put a sane interval back. Re-arming it at zero
        # would therefore spin: fire, see the in-flight guard, return, fire
        # again, for as long as the background process walk takes (tens to
        # hundreds of milliseconds), while the watchdog kept re-nudging
        # because _tracked is not cleared until that walk lands. A singleShot
        # gets the immediate poll with no interval to restore, and the
        # scheduled timer keeps its own cadence untouched — the freshly reset
        # activity time above is what makes the NEXT interval the fast one.
        QTimer.singleShot(0, self._poll)

    # ── Poll ──────────────────────────────────────────────────────────────────

    def _poll(self):
        # Check emergency flag set by signal handler.
        # Reset the flag after saving so the monitor keeps running
        # (a stray SIGINT should not permanently disable polling).
        if self._emergency_flag:
            self._emergency_flag = False
            self._emergency_save_all()
            # Allow _emergency_save_all to run again if needed
            self._emergency_saved = False

        # The psutil process iteration is the one intrinsically heavy part
        # of the poll (tens/hundreds of ms with many processes) and used to
        # run on the GUI thread — the perceptible startup freeze while the
        # sidebar still said offline. It now runs on a worker thread; the
        # continuation (_process_snapshot: diffs, matching, signals) stays
        # on the GUI thread via the queued signal. Overlapping polls are
        # skipped instead of queued.
        if self._snapshot_in_flight:
            if time.monotonic() - self._snapshot_started < _SNAPSHOT_STUCK_S:
                return
            # Not slow: lost. Without this, one pass that never returned left
            # every later poll returning here, silently, until the app was
            # restarted.
            logger.warning(
                f"Process snapshot has been running for over "
                f"{_SNAPSHOT_STUCK_S:.0f}s — giving up on it and polling again")
            self._abandon_snapshot()
        self._snapshot_in_flight = True
        self._snapshot_started = time.monotonic()
        epoch = self._snapshot_epoch

        def _bg():
            try:
                current = self._snapshot()
            except Exception as e:
                logger.debug(f"Snapshot thread error: {e}")
                current = {}
            try:
                self._snapshot_ready.emit((epoch, current))
            except Exception as e:
                # If emit itself fails (e.g. the QObject was already torn
                # down mid-shutdown), _on_snapshot_ready never runs and
                # _snapshot_in_flight would otherwise never be reset —
                # every later poll would then silently no-op forever.
                logger.debug(f"Snapshot emit failed: {e}")
                if epoch == self._snapshot_epoch:
                    self._snapshot_in_flight = False

        threading.Thread(target=_bg, daemon=True,
                         name="monitor-snapshot").start()

    def _on_snapshot_ready(self, payload):
        epoch, current = payload
        if epoch != self._snapshot_epoch:
            # Answered after it was given up on: a newer pass is (or was) the
            # real one, and this describes the process table of before the
            # sleep. Its flag is not ours to clear either.
            logger.debug("Process snapshot answered late — ignored")
            return
        self._snapshot_in_flight = False
        if not self._active:
            return
        self._process_snapshot(current)

    def _process_snapshot(self, current: dict):
        self._fast_poll_count += 1

        if not self._baseline_done:
            with self._data_lock:
                self._running = current
            logger.info(
                f"Process monitor baseline: {len(current)} processes — "
                "watching for NEW ones only"
            )

            # Check baseline processes against library - detect known games already running
            for key, info in current.items():
                name, exe = info["name"], info["exe"]

                # Check if this process is in our library
                entry, verified = self._match_process(name, exe)
                if entry is not None and not verified:
                    self._prompt_unverified_after_runtime(entry, name, key)
                    continue

                if entry:
                    # Known game - track it but wait for runtime threshold before showing popup
                    entry.mark_played()
                    get_library().update_game(entry)
                    with self._data_lock:
                        self._register_tracked_locked(key, entry)
                    
                    # Check runtime before emitting signal
                    def check_baseline_known_game_runtime(_pid=key[0], _game_id=entry.id, _exe=exe, _key=key):
                        with self._data_lock:
                            if _key not in self._tracked:
                                return  # process already exited
                        try:
                            proc = psutil.Process(_pid)
                            actual_create_time = proc.create_time()
                            runtime = time.time() - actual_create_time

                            if runtime >= _MIN_RUNTIME_SECONDS:
                                # Re-fetch fresh entry from library
                                fresh = get_library().get_by_id(_game_id)
                                if fresh and not self._has_tracked_ancestor(_pid, fresh.id):
                                    self.game_launched.emit(fresh, _exe)
                                    logger.info(f"Baseline: Known game launched after {runtime:.1f}s: {fresh.name} (pid={_pid})")
                        except Exception:
                            # Process might have exited, that's fine
                            pass

                    # Schedule runtime check
                    QTimer.singleShot(_MIN_RUNTIME_SECONDS * 1000, check_baseline_known_game_runtime)
                    logger.info(f"Baseline: Known game detected, waiting {_MIN_RUNTIME_SECONDS}s: {entry.name} (pid={key[0]})")
            # Set baseline flag AFTER all timers are scheduled to avoid
            # processes appearing in between being misclassified.
            self._baseline_done = True
            # Don't track unknown processes at baseline - only watch for NEW ones
            self._update_polling_interval()
            return

        # Track new processes and update activity
        new_processes_found = False
        for key, info in current.items():
            if key in self._running:
                continue           # already known

            name, exe = info["name"], info["exe"]

            # Check if this process is in our library
            entry, verified = self._match_process(name, exe)
            if entry is not None and not verified:
                # Matched on the name alone (unreadable process path). Do NOT
                # start tracking a game we can't confirm this is — ask.
                # Does NOT reset the adaptive-polling activity clock: the
                # confirmation below runs on its own timer regardless of the
                # main poll's rate, and a name-only match is exactly the
                # case least worth trusting as "the player is doing
                # something" — see _is_plausible_game's note on the same
                # question for the unknown-process branch below.
                #
                # Also skipped entirely on cooldown (see
                # _candidate_on_cooldown): a new pid every relaunch is the
                # NORMAL case for this branch (the path couldn't even be
                # verified), so without this a process that keeps
                # respawning under the same name scheduled a brand new
                # confirmation timer every single time, for an answer that
                # had not changed since the last one.
                if not self._candidate_on_cooldown(exe):
                    self._prompt_unverified_after_runtime(entry, name, key)
                continue

            if entry:
                # Known game - track it but wait for runtime threshold before showing popup
                new_processes_found = True
                entry.mark_played()
                get_library().update_game(entry)
                with self._data_lock:
                    self._register_tracked_locked(key, entry)
                
                # Check runtime before emitting signal
                def check_known_game_runtime(_pid=key[0], _game_id=entry.id, _exe=exe, _key=key):
                    with self._data_lock:
                        if _key not in self._tracked:
                            return  # process already exited
                    try:
                        proc = psutil.Process(_pid)
                        actual_create_time = proc.create_time()
                        runtime = time.time() - actual_create_time

                        if runtime >= _MIN_RUNTIME_SECONDS:
                            # A launch that shows the URL its card lacks completes the card (see core.launch_urls.learn_launch_url)
                            from core.launch_urls import learn_launch_url
                            learn_launch_url(_game_id, _pid, _exe)
                            # Re-fetch fresh entry from library
                            fresh = get_library().get_by_id(_game_id)
                            if fresh is not None and fresh.tidy_wrapper_versions():
                                get_library().update_game(fresh)         # (a card an earlier build left with its launcher stub as a second program)
                            self._prune_wrapper_versions(_game_id, _pid)
                            self._settle_path_change(_game_id, _exe, _pid)
                            if fresh and not self._has_tracked_ancestor(_pid, fresh.id):
                                self.game_launched.emit(fresh, _exe)
                                logger.info(f"Known game launched after {runtime:.1f}s: {fresh.name} (pid={_pid})")
                    except Exception:
                        # Process might have exited, that's fine
                        pass

                # Schedule runtime check
                QTimer.singleShot(_runtime_check_delay_ms(key[0]), check_known_game_runtime)
                logger.info(f"Known game detected, waiting for {_MIN_RUNTIME_SECONDS}s of runtime: {entry.name} (pid={key[0]})")
            else:
                # Unknown process - check if it could be a game
                if self._is_plausible_game(exe):
                    rel_exe, rel_entry = self._related_program(key[0], exe)
                    if rel_entry is not None:
                        # A program of a game that is already being tracked (the game's own child, or its launcher):
                        # one game, one session - the same rule as for a child that matches the library itself.
                        self._note_related(exe, rel_exe)
                        with self._data_lock:
                            self._register_tracked_locked(key, rel_entry)
                        logger.info(f"{exe} is a program of {rel_entry.name} ({rel_exe}) - part of its session, not announced")
                        continue
                    # Deliberately does NOT reset the adaptive-polling
                    # activity clock. _is_plausible_game excludes only
                    # system directories — "everything else is fair game" —
                    # which any ordinary program launching from outside
                    # Program Files satisfies just as well as an actual
                    # game does. Resetting on every one of those kept the
                    # poll pinned to its fastest tier for whole sessions
                    # where nothing the user was tracking ever ran; the
                    # confirmation below has its own timer and needs none
                    # of that.

                    # Wait a bit longer to ensure process stays active before showing popup
                    def check_runtime(_runtime_check_exe=exe, _key=key):
                        try:
                            proc = psutil.Process(_key[0])
                            if not proc.is_running():
                                return
                            actual_create_time = proc.create_time()
                            runtime = time.time() - actual_create_time
                            if runtime >= _MIN_RUNTIME_SECONDS:
                                with self._data_lock:
                                    already_seen = _runtime_check_exe in self._seen_unknown_exes
                                    if not already_seen:
                                        self._seen_unknown_exes.add(_runtime_check_exe)
                                if not already_seen:
                                    rel_exe, _rel_entry = self._related_program(_key[0], _runtime_check_exe)
                                    if rel_exe:
                                        self._note_related(_runtime_check_exe, rel_exe)
                                        logger.info(f"{_runtime_check_exe} is part of the same game as {rel_exe}")
                                    # Try to get appid from parent process (launcher)
                                    # In order of how real the reference is: the URL the game was started with, caught on its way to the launcher
                                    # (a desktop icon, a link: core.launch_urls); what the launcher process itself shows; and, for a game started from the
                                    # launcher's own Play button - which hands over no URL at all - the game its install folder belongs to.
                                    from core.launch_urls import url_for_process
                                    appid = url_for_process(_key[0], _runtime_check_exe) or _get_launcher_appid(_key[0])
                                    if not appid:
                                        from core.resolvers import launcher_url_for_exe
                                        appid = launcher_url_for_exe(_runtime_check_exe)
                                    if appid:
                                        _remember_pending_appid(_runtime_check_exe, appid)
                                        logger.info(f"Detected launcher appid={appid} for {_runtime_check_exe}")
                                    # Generic exe stems ("Game", "Launcher"…) are
                                    # replaced with the install-folder name so the
                                    # overlay/auto-add never proposes a meaningless
                                    # title (and cloud-save matching uses a real name).
                                    from core.save_detector import derive_display_name
                                    display_name = derive_display_name(_runtime_check_exe)
                                    self.unknown_game_detected.emit(display_name, _runtime_check_exe)
                                    logger.info(f"Unknown process detected after {runtime:.1f}s: {display_name} (pid={_key[0]})")
                        except Exception:
                            pass
                    
                    # Track as None so exit handler can clean up — regardless
                    # of cooldown, THIS pid still needs its exit noticed.
                    with self._data_lock:
                        self._tracked[key] = None
                    # Schedule runtime check with a buffer to account for
                    # timing issues — skipped when this exe already got one
                    # recently (see _candidate_on_cooldown): the answer for
                    # "is this a game" hasn't changed since the last spawn,
                    # so there is nothing new for another timer to learn.
                    if not self._candidate_on_cooldown(exe):
                        QTimer.singleShot(_runtime_check_delay_ms(key[0]), check_runtime)
                else:
                    # Not a plausible game, track as None but don't show popup
                    with self._data_lock:
                        self._tracked[key] = None

        # Exited processes — compute gone set and collect data under a single lock.
        # A game's playtime session ends only when its LAST tracked process
        # exits: multi-process games (RPG Maker/NW.js spawn several "Game"
        # processes) must count the session ONCE, not once per child.
        with self._data_lock:
            running_keys = set(self._running)
            gone = running_keys - set(current)
            gone_data: list[tuple] = []
            # Unanswered "is this really that game?" prompts whose process is
            # now gone. Dropped from _unverified_prompted too, so a later
            # launch in this session asks again instead of staying silent
            # about a question that was never actually answered.
            withdrawn: list[tuple] = []
            for key in gone:
                pending = self._unverified_pending.pop(key, None)
                if pending is not None and not any(
                        v == pending for k, v in self._unverified_pending.items()):
                    self._unverified_prompted.discard(pending)
                    withdrawn.append(pending)
                entry = self._tracked.pop(key, None)
                self._first_seen.pop(key, None)
                info = self._running.get(key, {})
                exe = info.get("exe", "")
                seen = exe and exe in self._seen_unknown_exes
                finished_session = None
                if entry is not None:
                    sess = self._game_sessions.get(entry.id)
                    if sess is not None:
                        sess["procs"].discard(key)
                        if not sess["procs"]:
                            finished_session = self._game_sessions.pop(entry.id)
                    else:
                        finished_session = {"start": time.time(), "last_save": time.time(), "procs": set()}
                gone_data.append((key, entry, finished_session, exe, seen))

        for proc_name, game_id in withdrawn:
            logger.info(f"Withdrawing unanswered match prompt for {proc_name!r} "
                        "— the process exited")
            self.game_match_unverified_gone.emit(proc_name, game_id)

        for key, entry, finished_session, exe, seen in gone_data:
            if entry is not None:
                if finished_session is None:
                    # Other processes of the same game are still running —
                    # the session (and its playtime) continues.
                    logger.debug(
                        f"Process of {entry.name} exited (pid={key[0]}), "
                        "session continues with remaining processes"
                    )
                    continue
                # Calculate playtime since last save (not total time)
                now_ts = time.time()
                playtime_seconds = int(now_ts - finished_session["last_save"])
                session_seconds = int(now_ts - finished_session["start"])
                if playtime_seconds > 0 or session_seconds > 0:
                    lib = get_library()
                    # (the save folders are walked here, before the lock: it is held by everything that
                    # reads the library, and a walk reads the disk)
                    saves_changed = entry._saves_changed_since_sync()
                    # Use atomic field-level update to avoid clobbering
                    # concurrent changes (e.g. mark_backed_up from backup thread).
                    with lib._lock:
                        live = lib._games.get(entry.id)
                        if live is not None:
                            if playtime_seconds > 0:
                                live.add_playtime(playtime_seconds)
                            if session_seconds > 0:
                                # Full session length (launch → exit),
                                # shown by the library card's playtime hover.
                                live.last_session_seconds = session_seconds
                            live.mark_played(saves_changed)
                        else:
                            logger.warning(f"Game {entry.name} was removed from library during play, skipping playtime update")
                    if live is not None:
                        lib._schedule_save()
                        # Tell the UI, not just the disk. The block above is
                        # an in-place mutation under lib._lock (deliberately —
                        # add_playtime ACCUMULATES and a read-modify-write via
                        # update_game would drop a concurrent writer's change),
                        # and in-place means no game_updated goes out. The card
                        # therefore kept showing the playtime and "last played"
                        # from BEFORE the session that had just ended, until
                        # some unrelated rebuild happened to refresh it.
                        lib.notify_updated(entry.id)
                    logger.info(f"Added {playtime_seconds}s playtime to {entry.name} (session: {session_seconds}s)")

                self.game_exited.emit(entry)
                logger.info(f"Game exited: {entry.name} (pid={key[0]})")
            else:
                # Unknown process (was tracked as None) — notify for post-exit proposal
                if seen:
                    self.unknown_game_exited.emit(exe)
                    logger.debug(f"Unknown process exited: {exe} (pid={key[0]})")

        with self._data_lock:
            # Preserve entries added by start_tracking() during this poll cycle.
            # Merge any keys in self._running that are not in current but ARE
            # tracked — these may have been added by start_tracking() between
            # _snapshot() and now.
            for key in list(self._running):
                if key not in current and key in self._tracked:
                    current[key] = self._running[key]
            self._running = current

        # Update activity tracking and adaptive polling
        if new_processes_found:
            self._last_activity_time = time.time()
            self._fast_poll_count = 0  # Reset fast poll counter on activity
        
        # Update polling interval based on activity
        self._update_polling_interval()

    # ── Public helpers ────────────────────────────────────────────────────────

    @property
    def is_active(self) -> bool:
        return self._active

    def has_running_game(self) -> bool:
        """Fast boolean check if any tracked game is running (zero-copy)."""
        with self._data_lock:
            return any(e is not None for e in self._tracked.values())

    def is_playing(self, game_id: str) -> bool:
        """Fast boolean check if a specific game is being played (zero-copy)."""
        if not game_id:
            return False
        with self._data_lock:
            return any(e is not None and e.id == game_id
                       for e in self._tracked.values())

    def currently_playing(self) -> list[GameEntry]:
        """Return all known games currently being tracked (one entry per
        game, even when the game runs as multiple processes)."""
        with self._data_lock:
            by_id: dict[str, GameEntry] = {}
            for e in self._tracked.values():
                if e is not None and e.id not in by_id:
                    by_id[e.id] = copy.deepcopy(e)
            return list(by_id.values())

    def refresh_tracked(self):
        """Re-evaluate all currently-tracked-None processes against the current library.
        Call this after a game is added to the library mid-session.
        """
        lib = get_library()
        with self._data_lock:
            items = list(self._tracked.items())
        for key, entry in items:
            if entry is not None:
                continue   # already matched
            with self._data_lock:
                info = self._running.get(key, {})
            name, exe = info.get("name", ""), info.get("exe", "")
            if not name and not exe:
                continue
            # Late-match after the user added a game. An unverified (name-only)
            # match is skipped rather than prompted: a process whose path is
            # unreadable never became a tracked-unknown in the first place
            # (_is_plausible_game needs an existing path), so this branch can
            # only be reached with real path evidence.
            found, verified = self._match_process(name, exe)
            if found and verified:
                found.mark_played()
                lib.update_game(found)
                with self._data_lock:
                    self._register_tracked_locked(key, found)
                if not self._has_tracked_ancestor(key[0], found.id):
                    self.game_launched.emit(found, exe)
                    logger.info(f"Late-match: {found.name} (pid={key[0]}) now in library")


    def clear_seen_exe(self, exe_path: str):
        """Allow overlay to re-show for this exe (e.g. after game removed)."""
        with self._data_lock:
            self._seen_unknown_exes.discard(exe_path)

    def find_pid_by_exe(self, exe_path: str) -> int:
        """Find PID of a running process by exe path. Returns 0 if not found."""
        try:
            target = Path(exe_path).resolve()
        except (OSError, ValueError):
            return 0
        with self._data_lock:
            running_snapshot = list(self._running.items())
        for key, info in running_snapshot:
            exe = info.get("exe", "")
            if not exe:
                continue
            try:
                if Path(exe).resolve() != target:
                    continue
            except (OSError, ValueError):
                continue
            # self._running is a cache from the general poll's last
            # snapshot cycle, not a live view — a process that exited
            # since then can sit here, stale, until that poll's own
            # cadence catches up. While a game is being tracked, that
            # poll deliberately backs off (this loop belongs to the
            # game, not to us), so the window a dead pid can linger in
            # here isn't just a race, it can be real seconds. Trusting
            # it blindly means this "succeeds" against a process that
            # no longer exists, and the live-tracking loop — which has
            # no other way to learn the game exited — keeps believing
            # it's still playing. Verify before trusting the cache, and
            # keep looking: another entry may still be a genuine hit.
            try:
                proc = psutil.Process(key[0])
                if not proc.is_running():
                    continue
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
            # A Chromium/Electron/NW.js-based game runs its GPU, renderer,
            # utility, and crashpad-handler processes from this SAME exe
            # binary — only distinguished by a --type= command-line flag,
            # invisible to an exe-path match. These can and do outlive the
            # main process by a few seconds during shutdown (crashpad-
            # handler especially, since its whole job is finishing up
            # after the main process is already gone), so matching on exe
            # path alone means a lingering child gets mistaken for the
            # game itself still running — exactly the "never detected as
            # closed" case. The main/browser process carries no --type=
            # flag; only its sandboxed children do.
            try:
                if "--type=" in " ".join(proc.cmdline()):
                    continue
            except Exception:
                pass   # can't read cmdline — accept it rather than lose a genuine match
            return key[0]
        return 0

    def find_game_process(self, game_id: str, exe_path: str) -> int:
        """Find the actual game process PID, handling launcher→child scenarios.

        Search order:
        1. Tracked games by game_id (fastest — already matched by monitor)
        2. Running processes by exe_path (direct match)
        3. Child/sibling processes near the exe's directory (launcher→game pattern)

        Returns PID or 0 if not found.
        """
        if not PSUTIL_AVAILABLE:
            return 0

        # 1. Check tracked games — and prune any dead entries for this
        # game_id found along the way, rather than leaving them to sit in
        # _tracked/_game_sessions forever. A stale entry doesn't change
        # whether this search has to fall through to Steps 2/3 (a dead pid
        # is still checked, still confirmed dead, every single call) — it
        # only means the dict never stops growing.
        found_pid = 0
        dead_keys = []
        with self._data_lock:
            for key, entry in self._tracked.items():
                if entry is not None and entry.id == game_id:
                    try:
                        proc = psutil.Process(key[0])
                        # is_running() alone isn't enough: it only confirms
                        # *some* process currently holds this pid number, not
                        # that it's the SAME process instance we tracked. The
                        # OS can and does recycle a pid once the original
                        # exits — key[1] is the create_time we cached
                        # specifically to tell those apart (same identity
                        # scheme _snapshot() already uses), so confirm the
                        # live process at this pid is still the one we
                        # started with before trusting it.
                        if proc.is_running() and round(proc.create_time(), 1) == key[1]:
                            if not found_pid:
                                found_pid = key[0]
                        else:
                            dead_keys.append(key)
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        dead_keys.append(key)
            for key in dead_keys:
                self._tracked.pop(key, None)
                self._first_seen.pop(key, None)
                sess = self._game_sessions.get(game_id)
                if sess is not None:
                    sess["procs"].discard(key)
        if dead_keys:   # [DIAG]
            logger.info(f"[DIAG] find_game_process game_id={game_id}: "
                        f"pruned {len(dead_keys)} dead tracked pid(s) {[k[0] for k in dead_keys]} "
                        f"for this game — they were tracked, now confirmed gone")
        if found_pid:
            # The common case — the live-tracking loop calls this once per
            # tick (every 60s, backing off to 5 min) for as long as a game
            # runs, and this is a HIT almost every time. Debug: it narrated
            # nothing but "still running" for the length of every session.
            logger.debug(f"[DIAG] find_game_process game_id={game_id}: "
                        f"step 1 HIT pid={found_pid}")
            return found_pid

        # [DIAG] temporary — remove once we know what's actually happening.
        sess = self._game_sessions.get(game_id)
        session_age = round(time.time() - sess["start"], 1) if sess else None

        # 2. Direct exe match in running dict
        pid = self.find_pid_by_exe(exe_path)
        if pid:
            logger.debug(f"[DIAG] find_game_process game_id={game_id}: "
                        f"step 1 miss, step 2 HIT pid={pid}, session_age={session_age}s")
            self._remember_resolved_pid(game_id, pid)
            return pid

        # 3. Launcher→child pattern: find the largest non-system process whose
        #    exe is in the same directory (or a subdirectory) as the registered exe.
        #    This handles cases where launcher.exe spawns game_actual.exe in the
        #    same install folder.
        try:
            exe_dir = Path(exe_path).resolve().parent
        except (OSError, ValueError):
            logger.info(f"[DIAG] find_game_process game_id={game_id}: "
                        f"step 1+2 miss, can't resolve exe_dir from {exe_path!r}, "
                        f"session_age={session_age}s")
            return 0

        # Import outside the lock to avoid potential deadlock with the
        # import machinery on first invocation.
        from core import is_relative_to

        # Snapshot running dict under lock, then do expensive I/O outside
        # to avoid holding _data_lock during psutil/Path.resolve calls.
        with self._data_lock:
            running_snapshot = list(self._running.items())

        best_pid = 0
        best_mem = 0
        candidates = []   # [DIAG]
        for key, info in running_snapshot:
            exe = info.get("exe", "")
            if not exe:
                continue
            try:
                proc_path = Path(exe).resolve()
                # Check if the process exe is inside the game's install directory
                if proc_path.parent == exe_dir or is_relative_to(proc_path.parent, exe_dir):
                    # Prefer the process using the most memory (likely the actual game)
                    try:
                        proc = psutil.Process(key[0])
                        mem = proc.memory_info().rss
                        age = round(time.time() - proc.create_time(), 1)
                        candidates.append((info.get("name", "?"), key[0], mem, age))
                        if mem > best_mem:
                            best_mem = mem
                            best_pid = key[0]
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        candidates.append((info.get("name", "?"), key[0], -1, -1))
                        if not best_pid:
                            best_pid = key[0]
            except (OSError, ValueError, RuntimeError, RecursionError):
                continue

        # [DIAG] full candidate dump — every process step 3 considered inside
        # exe_dir, its memory in MB and how long it had been running, and
        # which one won. This is the one log line that will actually show us
        # whether something is out-competing the game, whether the pick
        # changes call to call, and how far into the session this is
        # happening — rather than guessing further.
        if candidates:
            cand_str = "; ".join(
                f"{n!r} pid={p} mem={(m // (1024*1024)) if m >= 0 else '?'}MB age={a}s"
                for n, p, m, a in candidates
            )
            logger.info(f"[DIAG] find_game_process game_id={game_id} step 3 "
                        f"session_age={session_age}s exe_dir={exe_dir} "
                        f"candidates: {cand_str} -> picked pid={best_pid}")
        else:
            logger.info(f"[DIAG] find_game_process game_id={game_id} step 3 "
                        f"session_age={session_age}s exe_dir={exe_dir}: "
                        f"NO candidates found at all")

        if best_pid:
            logger.info(f"Found game process via directory match: PID {best_pid} "
                       f"(game_id={game_id}, install_dir={exe_dir})")
            self._remember_resolved_pid(game_id, best_pid)
        return best_pid

    def _remember_resolved_pid(self, game_id: str, pid: int) -> None:
        """Backfill a PID found the expensive way (Steps 2-3 above) into
        _tracked, keyed the same way the normal poll's match+track flow
        keys it — (pid, create_time) -> entry.

        Without this, a game whose live process never exactly equals
        entry.exe_path in _tracked (a launcher→child game where only the
        launcher's pid got tracked, or a freshly overlay-added game whose
        exe_path is a fuzzy-resolved guess) fails Step 1 forever: every
        caller pays the full Step 2/3 walk again, every time. The
        live-tracking loop calls find_game_process once per tick, 60s
        apart, for the whole session — that walk is a Path.resolve() over
        every non-ignored process on the machine (Step 2), and for Step 3
        a second resolve pass plus a memory_info() per candidate in the
        install directory, repeating on a background thread every single
        tick instead of once. Registering the resolved pid here means the
        NEXT tick's Step 1 finds it via a plain dict scan and a single
        is_running() check — no path resolution at all — the same cheap
        path a game tracked through the normal launch flow already takes.
        """
        try:
            proc = psutil.Process(pid)
            if not proc.is_running():
                return
            key = (pid, round(proc.create_time(), 1))
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return
        entry = get_library().get_by_id(game_id)
        if entry is None:
            return
        with self._data_lock:
            if key not in self._tracked:
                self._register_tracked_locked(key, entry)
                logger.debug(f"Backfilled tracked pid {pid} for game_id={game_id} "
                            "so future find_game_process calls take the cheap path")

    def get_tracked_snapshot(self) -> dict:
        """Return a thread-safe snapshot of tracked processes."""
        with self._data_lock:
            return {k: copy.deepcopy(v) for k, v in self._tracked.items()}

    def is_playing(self, game_id: str) -> bool:
        """Whether *game_id* has a tracked process right now.

        A dict scan comparing ids, and nothing else. The callers that only
        need this answer were going through currently_playing(), which
        DEEP-COPIES every tracked GameEntry — save paths, tags, history — to
        build a list they then reduced back to a set of ids. Cheap enough to
        be asked on the GUI thread, which currently_playing() was not.
        """
        if not game_id:
            return False
        with self._data_lock:
            return any(e is not None and e.id == game_id
                       for e in self._tracked.values())

    def tracked_pid_for(self, game_id: str) -> int:
        """A pid tracked for *game_id*, or 0. No process-table walk.

        The fallback find_game_process falls back to; kept separate so a
        caller that already knows the game is tracked never pays for the
        launcher/child search.
        """
        if not game_id:
            return 0
        with self._data_lock:
            for key, entry in self._tracked.items():
                if entry is not None and entry.id == game_id:
                    return key[0]
        return 0

    def tracked_process_start_time(self, game_id: str) -> float:
        """When the tracked process for *game_id* was created (epoch
        seconds), or 0 if it isn't tracked.

        Same no-process-table-walk cost as tracked_pid_for — the create_time
        is already cached as the second half of the tracking key (see
        _snapshot's identity scheme), so this is a dict scan, not a fresh
        psutil call. Lets a caller distinguish a file this exact session
        wrote from one that was already different before it started,
        without picking an arbitrary "how recent counts" window: anything
        written at or after this timestamp was this process, full stop.
        """
        if not game_id:
            return 0.0
        with self._data_lock:
            for key, entry in self._tracked.items():
                if entry is not None and entry.id == game_id:
                    return key[1]
        return 0.0

    def session_start_time(self, game_id: str) -> float:
        """When the current session of *game_id* started (epoch seconds), or 0 if it has none.

        The very start the exit handler measures the session it records from (``session_seconds``), so a
        live counter built on this agrees with what ends up in the library afterwards - and a session
        of several processes (a launcher and the game) is one session, not one per process."""
        if not game_id:
            return 0.0
        with self._data_lock:
            sess = self._game_sessions.get(game_id)
            return float(sess["start"]) if sess else 0.0

    def start_tracking(self, entry, exe_path: str):
        """Add a game to tracked processes (thread-safe public API).

        A game added while it is ALREADY RUNNING — the overlay's "add this
        to my library" during a session — has, from everything downstream's
        point of view, just been launched: nothing has watched its saves,
        nothing has started its in-game backup timer, and nothing has
        recorded that it is being played. This used to register the pid and
        stop there, on the assumption that refresh_tracked (fired by the
        library's game_added signal) had already done the launch half.

        That assumption holds only while the process is sitting in _tracked
        as an unknown AND _match_process verifies it — and when it does not,
        the failure is completely silent: the game is tracked, so nothing
        looks wrong, but no watcher is armed, live tracking never runs, no
        saves are discovered during the session or offered at exit, and
        last_played is never written. So the launch half is done HERE, where
        the registration actually happens, and refresh_tracked's own emit is
        left alone — whichever gets there first wins and the other sees the
        entry already registered and does nothing.
        """
        current_processes = self._snapshot()
        for key, info in current_processes.items():
            if info["exe"] != exe_path:
                continue
            with self._data_lock:
                previous = self._tracked.get(key)
                self._register_tracked_locked(key, entry)
                if key not in self._running:
                    self._running[key] = info
            logger.info(f"Started tracking game: {entry.name} (pid={key[0]})")
            already_launched = (previous is not None
                                and getattr(previous, "id", None) == entry.id)
            if not already_launched:
                try:
                    entry.mark_played()
                    get_library().update_game(entry)
                except Exception:
                    logger.debug("Could not stamp last_played on %s",
                                 entry.name, exc_info=True)
                # Same guard refresh_tracked uses: a launcher already
                # tracked for this game owns the session, and emitting for
                # its child would run every subscriber a second time.
                if not self._has_tracked_ancestor(key[0], entry.id):
                    self.game_launched.emit(entry, exe_path)
            return


_monitor: ProcessMonitor | None = None
_monitor_lock = threading.Lock()


def get_monitor() -> ProcessMonitor:
    global _monitor
    if _monitor is None:
        with _monitor_lock:
            if _monitor is None:
                from PySide6.QtWidgets import QApplication
                if QApplication.instance() is None:
                    raise RuntimeError("ProcessMonitor requires QApplication — create QApplication first")
                _monitor = ProcessMonitor()
    return _monitor