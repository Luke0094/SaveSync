"""
PyInstaller runtime hook — runs AFTER extraction, BEFORE main.py.

Single-instance enforcement via OS-native guards:
  - Windows: Named Mutex
  - Linux/macOS: flock on a per-user lock file in the temp directory

Also exposes close_bootloader_splash() for main.py.

This hook runs on EVERY launch of the frozen executable — including the
copies multiprocessing.Pool spawns for core.engines.wolf_lz4's seed search
(the frozen build has no separate worker binary; a "worker process" IS
another launch of the same .exe, with special bootstrap arguments). Without
the guard below, each of those workers hit the single-instance check here,
found the mutex already held by the real instance, pinged it to come to the
foreground, and exited — before main.py's own multiprocessing.freeze_support()
ever got a chance to run. With one ping per worker per pool retry, that is
what surfaced as the app camping on top of everything else, including while
minimized: the "second instance" signal is exactly "bring yourself to the
front". It also starved the search itself — a worker that exits here never
reaches _search_range, so the pool sits waiting on results that never
arrive, which is also why Cancel could not stop it (the code cancelling
checks only runs once a round of pool.imap_unordered() actually returns).
"""
import sys
import os
import json


def _is_multiprocessing_fork() -> bool:
    """Whether this launch is one of multiprocessing's own worker processes
    rather than a real second instance of the app — see the module
    docstring. Mirrors multiprocessing.spawn.is_forking()'s own check
    (undocumented but stable across Python versions: the parent always
    passes this as sys.argv[1] when spawning a frozen-app worker)."""
    return len(sys.argv) >= 2 and sys.argv[1] == '--multiprocessing-fork'


def _close_splash():
    """Close the bootloader splash if still alive.

    Every exception, not just ImportError. PyInstaller's pyi_splash module
    IMPORTS fine in a frozen build that has no splash configured and then
    raises KeyError('_PYI_SPLASH_IPC') at module level — so a build without
    one printed a traceback to stderr on every single launch. That is the
    Linux build, where the bootloader splash is not always available, and
    the message says nothing a user can act on.
    """
    try:
        import pyi_splash
        if pyi_splash.is_alive():
            pyi_splash.close()
    except Exception:
        pass


def _get_config_path() -> str:
    """Return the path to config.json (no heavy imports)."""
    if sys.platform == "win32":
        return os.path.join(os.environ.get("APPDATA", ""), "SaveSync", "config.json")
    elif sys.platform == "darwin":
        return os.path.join(os.path.expanduser("~"), "Library", "Application Support", "SaveSync", "config.json")
    else:
        xdg = os.environ.get("XDG_DATA_HOME", os.path.join(os.path.expanduser("~"), ".local", "share"))
        return os.path.join(xdg, "SaveSync", "config.json")


def _get_localised_msg() -> str:
    """Return a localised 'already running' message (best-effort)."""
    msg = "SaveSync is already running.\nCheck the system tray."  # i18n-ignore (table for the moment before i18n exists)
    try:
        cfg = _get_config_path()
        if os.path.isfile(cfg):
            with open(cfg, "r", encoding="utf-8") as f:
                lang = json.load(f).get("language", "en")
            msgs = {
                "it": "SaveSync è già in esecuzione.\nControlla la system tray.",  # i18n-ignore (table for the moment before i18n exists)
                "es": "SaveSync ya está en ejecución.\nRevisa la bandeja del sistema.",  # i18n-ignore (table for the moment before i18n exists)
                "fr": "SaveSync est déjà en cours d'exécution.\nVérifiez la barre des tâches.",  # i18n-ignore (table for the moment before i18n exists)
                "de": "SaveSync läuft bereits.\nÜberprüfen Sie die Taskleiste.",  # i18n-ignore (table for the moment before i18n exists)
                "pt": "SaveSync já está em execução.\nVerifique a bandeja do sistema.",  # i18n-ignore (table for the moment before i18n exists)
            }
            msg = msgs.get(lang, msg)
    except Exception:
        pass
    return msg


def _ping_primary_instance() -> bool:
    """Ask the already-running instance to bring itself to the foreground.
    Mirrors main._ping_running_instance — the pipe/socket name must match
    main._instance_show_name (per-user, non-word chars collapsed). The
    CONNECTION itself is the signal: the listener acts on newConnection and
    never reads, so nothing is written."""
    try:
        import re
        user = os.environ.get("USERNAME") or os.environ.get("USER") or "user"
        name = "SaveSyncShow-" + re.sub(r"\W+", "_", user)
        if sys.platform == "win32":
            import ctypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            # Explicit 64-bit-safe types: the default c_int restype truncates
            # INVALID_HANDLE_VALUE to -1 and valid handles could truncate too.
            k32.CreateFileW.restype = ctypes.c_void_p
            k32.CloseHandle.argtypes = [ctypes.c_void_p]
            GENERIC_WRITE = 0x40000000
            OPEN_EXISTING = 3
            ERROR_PIPE_BUSY = 231
            INVALID = ctypes.c_void_p(-1).value
            path = "\\\\.\\pipe\\" + name
            SQOS_IDENTIFICATION = 0x00100000 | 0x00010000     # (identification only: see main._ping_running_instance)
            handle = k32.CreateFileW(path, GENERIC_WRITE, 0, None, OPEN_EXISTING, SQOS_IDENTIFICATION, None)
            if handle in (None, INVALID) and ctypes.get_last_error() == ERROR_PIPE_BUSY:
                k32.WaitNamedPipeW(path, 1000)
                handle = k32.CreateFileW(path, GENERIC_WRITE, 0, None, OPEN_EXISTING, SQOS_IDENTIFICATION, None)
            if handle in (None, INVALID):
                return False
            k32.CloseHandle(handle)
            return True
        import socket
        import tempfile
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.settimeout(1.0)
            s.connect(os.path.join(tempfile.gettempdir(), name))
        finally:
            s.close()
        return True
    except Exception:
        return False


def _show_and_exit(msg: str):
    """Close splash, show a native message, and exit."""
    _close_splash()
    if sys.platform == "win32":
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, msg, "SaveSync", 0x00000030)
    else:
        # stderr fallback — on Linux/macOS the Tcl level already showed tk_messageBox
        print(f"SaveSync: {msg}", file=sys.stderr)
    sys.exit(1)


def _handoff():
    import instance_handoff       # (bundled: main.py imports it; standard library only)
    return instance_handoff


def _take_over(wait_lock) -> bool:
    """instance_handoff.take_over - and, should anything go wrong there (the module not bundled, an error), the
    running copy is kept, as before: never a launch that fails to start."""
    try:
        return _handoff().take_over(wait_lock)
    except Exception:
        return False


def _clear_legacy() -> bool:
    try:
        return _handoff().clear_legacy()
    except Exception:
        return True


def _check_single_instance():
    """Acquire an OS-native single-instance lock before main.py loads."""

    if sys.platform == "win32":
        # Windows: Named Mutex
        # Use WinDLL with use_last_error=True so ctypes atomically saves the
        # error code right after the FFI call.  Reading via the plain
        # ctypes.windll.kernel32.GetLastError() is unreliable because ctypes
        # may internally call other Windows APIs (e.g. GetProcAddress) that
        # overwrite the thread-local error before we can read it.
        import ctypes
        _kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        # Per session and per user (must stay in sync with main._single_instance_mutex_name): one fixed name in
        # "Global\" could be taken first by any other account, and SaveSync would refuse to start.
        import re
        _user = os.environ.get("USERNAME") or os.environ.get("USER") or "user"
        mutex_name = "Local\\SaveSyncSingleInstance-" + re.sub(r"\W+", "_", _user)
        _kernel32.CreateMutexW.restype = ctypes.c_void_p
        _kernel32.ReleaseMutex.argtypes = [ctypes.c_void_p]
        _kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = _kernel32.CreateMutexW(None, True, mutex_name)
        last_error = ctypes.get_last_error()
        if last_error == 183:  # ERROR_ALREADY_EXISTS
            # A newer version takes over from the copy running when the user agrees (instance_handoff.py, also what
            # main.py runs from source); the handle is the running copy's mutex, owned once that copy has ended.
            if handle and _take_over(lambda s: _handoff().wait_mutex(handle, s)):
                sys._savesync_mutex = handle
                return
            if handle:
                _kernel32.CloseHandle(handle)
            # Second launch = "show me the app": ping the running instance's
            # focus pipe (served by main.py via a native Win32 named pipe on
            # Windows, QLocalServer elsewhere) and exit silently. Falls back
            # to the message box when the ping can't be delivered. Name must
            # stay in sync with main._instance_show_name.
            if _ping_primary_instance():
                _close_splash()
                sys.exit(0)
            _show_and_exit(_get_localised_msg())
        if not _clear_legacy():     # (a 1.5.3 or earlier, other lock names, that the user keeps: shown, as above)
            _kernel32.ReleaseMutex(handle)
            _kernel32.CloseHandle(handle)
            if _ping_primary_instance():
                _close_splash()
                sys.exit(0)
            _show_and_exit(_get_localised_msg())
        sys._savesync_mutex = handle

    else:
        # Linux / macOS: flock
        try:
            import fcntl
        except ImportError:
            return  # platform without flock — rely on Tcl level only

        # Per user, in the temp directory (as the show socket is) - NOT inside the data directory, where two launches whose data directories
        # differ did not see each other. Must stay in sync with main._unix_lock_path.
        import re
        import tempfile
        data_dir = os.path.dirname(_get_config_path())
        user = os.environ.get("USERNAME") or os.environ.get("USER") or "user"
        # (the user's private runtime directory when there is one - must stay in sync with main._unix_lock_path)
        _runtime = os.environ.get("XDG_RUNTIME_DIR") or ""
        _base = _runtime if _runtime and os.path.isdir(_runtime) else tempfile.gettempdir()
        lock_path = os.path.join(_base, "SaveSyncLock-" + re.sub(r"\W+", "_", user))
        try:
            os.makedirs(data_dir, exist_ok=True)
            # Never through a symbolic link, and only this user's own file (main._open_own_lock_file).
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
            if hasattr(os, "getuid") and os.fstat(fd).st_uid != os.getuid():
                os.close(fd)
                raise OSError("the lock file belongs to another user")
            fh = os.fdopen(fd, "r+")
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            # Write PID
            fh.seek(0)
            fh.truncate()
            fh.write(str(os.getpid()))
            fh.flush()
            # Keep file handle alive for the whole process
            sys._savesync_lockfh = fh
            sys._savesync_lockpath = lock_path
        except (OSError, IOError):
            if _ping_primary_instance():
                _close_splash()
                sys.exit(0)
            _show_and_exit(_get_localised_msg())


# Execute only once — guard against re-import from main.py. Never for a
# multiprocessing worker: it is not a second instance of the app, and
# main.py (reached right after this hook) hands it straight to
# multiprocessing.freeze_support() instead of the real app entry point.
if not _is_multiprocessing_fork() and not getattr(sys, '_savesync_instance_checked', False):
    _check_single_instance()
    sys._savesync_instance_checked = True


# ── Public API for main.py ──────────────────────────────────────────────────

def _take_over_sentinel():
    """Re-open the sentinel file from Python so it stays locked after
    the Tcl interpreter (and its file handle) is shut down by pyi_splash.close().
    """
    data_dir = os.path.dirname(_get_config_path())
    sentinel = os.path.join(data_dir, ".savesync.running")
    try:
        # Keep handle alive — prevents file delete from other processes
        fh = open(sentinel, "a+")
        # The pid in it names the process that holds it (the Linux Tcl check reads it): Tcl's, i.e. this one's
        # bootloader - unless Tcl left the file alone because another copy held it then (instance_handoff took
        # over), and the file is new or that copy's.
        try:
            fh.seek(0)
            pid = fh.read().strip()
            if pid not in (str(os.getpid()), str(os.getppid())):
                fh.truncate(0)
                fh.write(str(os.getpid()))
                fh.flush()
        except (OSError, ValueError):
            pass
        sys._savesync_sentinel_fh = fh
        sys._savesync_sentinel_path = sentinel
    except OSError:
        pass


def close_bootloader_splash():
    """Dismiss the bootloader splash screen (called by main.py).

    Before closing the Tcl interpreter, re-open the sentinel from Python
    so the file lock is never released.
    """
    _take_over_sentinel()
    _close_splash()
