"""
SaveSync - Asking before Play starts something only the card vouches for.

A card's launch target - its executable, or its launcher link - is data, and
it can come from a library imported from a file (whose key is the same in every
install), from another PC, from a friend. Play hands it to the system as it is.
For a plain program, or a link of a launcher SaveSync knows, that is what
anyone expects. For a script, a shortcut (which can hold any command), a
program on a network share, or a link of a kind no game launcher SaveSync
knows uses, the player is asked first - once per card, and again only if the
target changes.

Nothing is refused. A genuine launch script, a game started through Proton or
Wine, a launcher SaveSync has never heard of: all still start, after one
answer. What the player sets themselves in Add/Edit on this PC is theirs and is
never asked about. The answers stay on this PC: they are a machine-specific
setting, so an imported file cannot carry approvals with it.
"""
import re
import sys

from core.zip_guard import NEVER_RESTORED_EXTENSIONS, suffix_of

# Saved per PC (see config_transfer._MACHINE_SPECIFIC_KEYS):
# {game_id: [approved target, casefolded]}.
APPROVED_KEY = "launch_approved_targets"

# Launchers whose links Play starts without asking. Lutris links have no "//"
# ("lutris:rungameid/12"), so the scheme is read up to the first colon.
KNOWN_LAUNCHER_SCHEMES = frozenset({
    "steam", "com.epicgames.launcher", "epic", "gog", "goggalaxy", "ubisoft",
    "uplay", "battlenet", "battle.net", "origin", "origin2", "ea", "eadm",
    "heroic", "itch", "amazon-games", "bethesdanet", "rockstar", "playnite",
    "lutris", "legendary", "savesync",
})
_SCHEME_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.\-]+):")

# A plain program: what a game's executable is, on any system.
_PROGRAM_SUFFIXES = frozenset({"", ".exe", ".app", ".appimage", ".x86_64", ".x86"})
_SCRIPT_SUFFIXES = frozenset({
    ".bat", ".cmd", ".ps1", ".psm1", ".vbs", ".vbe", ".js", ".jse", ".wsf",
    ".wsh", ".hta", ".py", ".pyw", ".jar", ".sh", ".command",
})
_SHORTCUT_SUFFIXES = frozenset({
    ".lnk", ".url", ".website", ".desktop", ".appref-ms", ".scf",
})
# Opened by a program that runs what is inside, or that mounts / connects / reconfigures something: not a game
# started by its own program the way a page or a ROM is.
_RISKY_OPEN_SUFFIXES = frozenset({
    ".pyz", ".pyzw", ".jnlp", ".rdp", ".theme", ".themepack", ".deskthemepack",
    ".iso", ".img", ".vhd", ".vhdx", ".diagcab", ".gadget", ".xbap", ".mht", ".mhtml",
    ".doc", ".dot", ".xls", ".xlsb", ".xlt", ".xla", ".ppt", ".pot", ".pps", ".wll",
    ".pl", ".rb", ".ps1xml", ".psc1", ".msh", ".msh1", ".msh2", ".mshxml", ".job", ".ins", ".isp",
})


def _is_absolute(target: str) -> bool:
    from pathlib import PurePosixPath, PureWindowsPath
    return PureWindowsPath(target).is_absolute() or PurePosixPath(target).is_absolute()


def is_unc_path(path) -> bool:
    """A path on another computer, told from its spelling alone - nothing on disk is touched: a UNC share in any of
    the forms Windows reads as one ("\\\\host\\share", "//host/share", the mixed "\\/host" and "/\\host",
    "\\\\?\\UNC\\host\\share") and the device namespace ("\\\\.\\"). "\\\\?\\C:\\..." is a local long path and is
    not one.

    Merely asking whether such a path exists makes Windows sign in to that computer with the user's credentials
    (an NTLM hash anyone listening there can take away), so a path that arrived from elsewhere - an imported
    configuration, a synced card - is checked with this BEFORE any file call."""
    s = str(path or "").strip().replace("/", "\\")
    if not s.startswith("\\\\"):
        return False
    low = s.lower()
    return not (low.startswith("\\\\?\\") and not low.startswith("\\\\?\\unc\\"))


def is_remote_path(path) -> bool:
    """is_unc_path, or - on Windows - a drive letter mapped to a network share: a program there is not on this
    PC, whatever letter it is reached by."""
    if is_unc_path(path):
        return True
    s = str(path or "").strip()
    if sys.platform != "win32" or len(s) < 2 or s[1] != ":" or not s[0].isalpha():
        return False
    try:
        import ctypes
        return ctypes.windll.kernel32.GetDriveTypeW(s[:2] + "\\") == 4      # DRIVE_REMOTE
    except Exception:
        return False


def looks_like_link(target: str) -> bool:
    """A launcher link rather than a file: "scheme:..." with a scheme longer
    than a drive letter."""
    return bool(_SCHEME_RE.match((target or "").strip()))


def launch_concern(target: str) -> str:
    """Why Play should ask before starting *target*, or "" when it need not.

    "link"     a link of a kind no game launcher SaveSync knows uses
    "network"  a program on another computer (a share)
    "script"   a script: it runs whatever commands it holds
    "shortcut" a shortcut: it can start any program with any command
    "program"  a file that runs code but is not a plain program
    """
    t = (target or "").strip()
    if not t:
        return ""
    if any(ord(c) < 32 or ord(c) == 127 for c in t):
        return "link" if looks_like_link(t) else "program"
    if looks_like_link(t):
        scheme = _SCHEME_RE.match(t).group(1).lower()
        if scheme in KNOWN_LAUNCHER_SCHEMES or scheme.startswith("ms-xbl-"):
            return ""       # (ms-xbl-<title>: an Xbox / Game Pass game's own link)
        return "link"
    if is_remote_path(t):   # (every spelling of a share, and a drive letter mapped to one)
        return "network"
    suffix = suffix_of(t)
    if suffix in _SCRIPT_SUFFIXES:
        return "script"
    if suffix in _SHORTCUT_SUFFIXES:
        return "shortcut"
    if not _is_absolute(t):
        # A bare name ("calc", "12345", "C:game.exe") is looked up the way a shell looks up a command - the current
        # folder and the PATH - so what starts is not the file a game's card points at.
        return "program"
    if suffix in _PROGRAM_SUFFIXES:
        return ""
    if suffix in NEVER_RESTORED_EXTENSIONS or suffix in _RISKY_OPEN_SUFFIXES:
        return "program"
    return ""               # a file opened by its own program (a page, a ROM)


def _norm(target: str) -> str:
    return (target or "").strip().casefold()


def _store() -> dict:
    from core.config_manager import get_config
    raw = get_config().get(APPROVED_KEY, {}) or {}
    return raw if isinstance(raw, dict) else {}


def is_approved(game_id: str, target: str) -> bool:
    """True when the player already said yes to *target* for this card here."""
    if not game_id or not target:
        return False
    return _norm(target) in {_norm(x) for x in (_store().get(game_id) or [])
                             if isinstance(x, str)}


def needs_asking(game_id: str, target: str) -> str:
    """The concern (see launch_concern) when Play must ask first, else ""."""
    concern = launch_concern(target)
    if not concern or is_approved(game_id, target):
        return ""
    return concern


def approve(game_id: str, target: str) -> None:
    """Remember a yes for *target* on this card - only for a target that is
    asked about at all, and replacing what this card had: a changed target is
    asked about again."""
    if not game_id or not launch_concern(target):
        return
    from core.config_manager import get_config
    store = dict(_store())
    kept = [x for x in (store.get(game_id) or []) if isinstance(x, str)]
    if _norm(target) in {_norm(x) for x in kept}:
        return
    # A card has two targets at most (its link and its executable): keep the
    # newest few, not a history.
    store[game_id] = (kept + [target.strip()])[-4:]
    get_config().set(APPROVED_KEY, store)


def shown(target: str) -> str:
    """*target* as the question shows it: control characters spelled out, so
    nothing in it is hidden from the player."""
    return "".join(c if ord(c) >= 32 and ord(c) != 127 else f"\\x{ord(c):02x}"
                   for c in (target or "").strip())
