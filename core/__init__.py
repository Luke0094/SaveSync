# SaveSync core package
import logging
import os
import time
from pathlib import Path

_log = logging.getLogger(__name__)


def to_local_dt(value):
    """Parse an ISO timestamp (str or datetime) and return an AWARE datetime
    converted to the user's LOCAL timezone, or None if unparseable.

    SaveSync stores several timestamps (notably BackupEntry.created_at) as
    NAIVE UTC — a bare ``fromisoformat`` + "convert only if tzinfo" check
    therefore displayed raw UTC as if it were local time. Naive inputs are
    treated as UTC here, aware inputs are converted as-is: every display
    site must go through this helper.
    """
    from datetime import datetime, timezone
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value))
        except (ValueError, TypeError):
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone()


def fmt_size(n) -> str:
    """Human-readable byte size ("618 B", "3.4 KB", "1.25 GB").

    The single canonical formatter — every size shown in the UI (backup
    rows, file lists, restore dialog, size_human) goes through here so
    the whole app renders sizes identically."""
    if n < 1024:        return f"{int(n)} B"
    if n < 1024**2:     return f"{n/1024:.1f} KB"
    if n < 1024**3:     return f"{n/1024**2:.1f} MB"
    if n < 1024**4:     return f"{n/1024**3:.2f} GB"
    return f"{n/1024**4:.2f} TB"


def restrict_to_owner(path) -> None:
    """Make *path* readable by its owner and nobody else.

    Two different mechanisms for the same intent. On Unix a chmod is the
    whole answer, and it was missing: a credential blob and the salt that
    protects it were written through Path.write_bytes, which obeys the
    umask — 0644 on a normal desktop, so every local account could read
    them. On Windows the mode bits do nothing and the ACL is what counts;
    that is handled where the providers already do it (sync.base).

    Best effort by design: a filesystem with no permission bits (a FAT
    stick, a network share) must not stop a credential from being saved.
    """
    import os
    import platform
    if platform.system() == "Windows":
        return
    try:
        os.chmod(path, 0o600)
    except OSError as exc:
        import logging
        logging.getLogger(__name__).debug(
            "Could not restrict %s to its owner: %s", path, exc)


def windows_system_exe(name: str) -> str:
    """A Windows tool ("icacls.exe", "regedit.exe") by its full path in the Windows folder - System32 first, then the
    Windows folder itself. Started by its bare name, CreateProcess looks in the program's own folder and the current
    one BEFORE the Windows folder, so a file of that name beside SaveSync (a Downloads folder) would run instead.
    The bare name when neither copy is there (nothing better to offer)."""
    root = os.environ.get("SystemRoot") or os.environ.get("windir") or r"C:\Windows"
    for folder in (os.path.join(root, "System32"), root):
        candidate = os.path.join(folder, name)
        if os.path.isfile(candidate):
            return candidate
    return name


def which_trusted(name: str):
    """shutil.which without the current folder: on Windows it searches the current folder before PATH, so a program
    of that name dropped where SaveSync was started from would be found first. Elsewhere the same as shutil.which."""
    import shutil
    import sys
    if sys.platform != "win32":
        return shutil.which(name)
    # (searched by hand: shutil.which on Windows may put the current folder back in front even of an explicit path)
    cwd = os.path.normcase(os.path.abspath(os.getcwd()))
    exts = [""] if os.path.splitext(name)[1] else \
        [e for e in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";") if e]
    for d in os.environ.get("PATH", "").split(os.pathsep):
        d = d.strip().strip('"')
        if not d or d == "." or os.path.normcase(os.path.abspath(d)) == cwd:
            continue
        for ext in exts:
            candidate = os.path.join(d, name + ext)
            if os.path.isfile(candidate):
                return candidate
    return None


def atomic_replace(src: Path, dst: Path, retries: int = 3, delay: float = 0.1) -> None:
    """Replace *dst* with *src* atomically, retrying on Windows lock errors.

    On Windows, Path.replace() can fail with PermissionError / OSError if
    another process (antivirus, indexer) holds a transient lock on the
    destination file.  This helper retries a few times with a short sleep.
    """
    for attempt in range(retries):
        try:
            src.replace(dst)
            return
        except OSError as e:
            if attempt < retries - 1:
                _log.debug(f"atomic_replace: attempt {attempt + 1} failed for {dst}: {e}, retrying...")
                time.sleep(delay)
            else:
                _log.error(f"atomic_replace: all {retries} attempts failed for {dst}: {e}")
                raise


def is_relative_to(path: Path, base: Path) -> bool:
    """Compatibility wrapper for Path.is_relative_to (Python 3.9+).

    Uses string comparison on resolved paths as the fallback, which is more
    robust on Windows where Path.relative_to() may fail due to case differences.
    """
    try:
        return path.is_relative_to(base)
    except AttributeError:
        # Python < 3.9 fallback — use string comparison (handles case on Windows)
        base_str = str(base.resolve())
        path_str = str(path.resolve())
        return path_str == base_str or path_str.startswith(base_str + os.sep)
