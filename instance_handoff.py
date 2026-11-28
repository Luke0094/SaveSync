"""
A launch that finds SaveSync already running.

The same version, or an older one: as before - the running copy is asked to come to the front, and the launch ends.

A NEWER version than the one running asks whether to close the running copy and start in its place: an update is
usually started while the previous version still sits in the tray. On Yes the running copy is asked to quit (what its
tray Quit does), and the launch waits for that process to end and takes the single-instance lock over.

The copy running may be from before this (1.5.3 or earlier - other lock names, no "quit" request):
  - Windows: it is sent WM_ENDSESSION, what Windows sends at sign-out (Qt runs aboutToQuit on it: the lock released,
    the monitors stopped, the settings saved), and ended if it is still there a few seconds later - its
    minimise-to-tray closeEvent cancels the quit itself when its window is open.
  - Linux/macOS: it ignores SIGTERM (core/monitor.py takes the signal over), so the user is asked to quit it from its
    tray, and the launch waits for that.

The request is one line on the show pipe/socket ("version", "quit"), the answer one line. A connection that writes
nothing is the "come to the front" ping every SaveSync sends, and is still taken as that.

Standard library only, and no project import at module level: the frozen Windows build runs this from
runtime_splash_hook.py, before main.py.
"""
import json
import os
import re
import sys
import time

WAIT_FOR_QUIT_S = 30        # a copy asked to quit: stops its monitors, saves its settings
LEGACY_GRACE_S = 5          # a 1.5.3 sent WM_ENDSESSION, before it is ended
VERSION_FILE = ".savesync.version"     # (read by the Tcl check in the specs, before Python exists)
LEGACY_MUTEX_NAME = "Global\\SaveSyncSingleInstance"      # 1.5.3 and earlier

_FALLBACK = {   # i18n-ignore (source-language fallback: read before i18n, when the locale file cannot be)
    "app.handoff_newer_question":
        "SaveSync {running} is running.\n\nClose it and start SaveSync {version} in its place?",  # i18n-ignore
    "app.handoff_older_question":
        "An older version of SaveSync is running.\n\nClose it and start SaveSync {version} in its place?",  # i18n-ignore
    "app.handoff_close_it_yourself":
        "An older version of SaveSync is running, and it cannot be closed from here.\n\n"  # i18n-ignore
        "Quit it from its tray icon (or with Ctrl+Q in its window), then choose Yes to start SaveSync {version}.",  # i18n-ignore
    "app.handoff_did_not_close":
        "The running SaveSync did not close.\nQuit it from its tray icon, then start SaveSync again.",  # i18n-ignore
}


# ── Names (main.py takes them from here; runtime_splash_hook.py keeps its own copy) ─────────────────────────────────

def _user_tag() -> str:
    user = os.environ.get("USERNAME") or os.environ.get("USER") or "user"
    return re.sub(r"\W+", "_", user)


def mutex_name() -> str:
    """The Windows single-instance mutex: in this session's own namespace and per user."""
    return "Local\\SaveSyncSingleInstance-" + _user_tag()


def show_name() -> str:
    """The pipe/socket a launch knocks on: per user."""
    return "SaveSyncShow-" + _user_tag()


def unix_lock_path() -> str:
    """The Unix single-instance lock: in the user's own runtime directory when there is one, else the temp one."""
    import tempfile
    runtime = os.environ.get("XDG_RUNTIME_DIR") or ""
    base = runtime if runtime and os.path.isdir(runtime) else tempfile.gettempdir()
    return os.path.join(base, "SaveSyncLock-" + _user_tag())


def legacy_unix_lock_path() -> str:
    """Where 1.5.3 and earlier kept it: always the temp directory."""
    import tempfile
    return os.path.join(tempfile.gettempdir(), "SaveSyncLock-" + _user_tag())


def data_dir() -> str:
    if sys.platform == "win32":
        return os.path.join(os.environ.get("APPDATA", "") or os.path.expanduser("~"), "SaveSync")
    if sys.platform == "darwin":
        return os.path.join(os.path.expanduser("~"), "Library", "Application Support", "SaveSync")
    xdg = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.join(xdg, "SaveSync")


def app_version() -> str:
    try:
        from core.constants import APP_VERSION     # (paths and names only - no Qt, nothing written)
        return APP_VERSION
    except Exception:
        return ""


def is_newer(mine: str, theirs: str) -> bool:
    def key(v):
        return tuple(int(n) for n in re.findall(r"\d+", v or "")[:4])
    return bool(key(mine)) and bool(key(theirs)) and key(mine) > key(theirs)


# ── The version file (the frozen builds' Tcl check reads it: same version → "already running" right there) ─────────

def write_version_file(version: str) -> None:
    try:
        os.makedirs(data_dir(), exist_ok=True)
        with open(os.path.join(data_dir(), VERSION_FILE), "w", encoding="utf-8") as f:
            f.write(f"{version}\n")
    except OSError:
        pass


def remove_version_file() -> None:
    try:
        os.unlink(os.path.join(data_dir(), VERSION_FILE))
    except OSError:
        pass


# ── Texts and questions (before Qt) ─────────────────────────────────────────────────────────────────────────────

def text(key: str, **values) -> str:
    """*key* in the language on file (the locale files are plain JSON), English when that cannot be read."""
    msg = _FALLBACK.get(key, key)
    try:
        lang = "en"
        cfg = os.path.join(data_dir(), "config.json")
        if os.path.isfile(cfg):
            with open(cfg, encoding="utf-8-sig") as f:
                lang = json.load(f).get("language", "en") or "en"
        for base in (os.path.dirname(os.path.abspath(__file__)), getattr(sys, "_MEIPASS", "")):
            loc = os.path.join(base, "i18n", "locales", f"{lang}.json")
            if base and os.path.isfile(loc):
                with open(loc, encoding="utf-8") as f:
                    data = json.load(f)
                section, _, leaf = key.partition(".")
                found = (data.get(section) or {}).get(leaf)
                if isinstance(found, str) and found.strip():
                    msg = found
                break
    except Exception:
        pass
    for name, value in values.items():
        msg = msg.replace("{" + name + "}", str(value))
    return msg


def close_splash() -> None:
    try:
        import pyi_splash
        if pyi_splash.is_alive():
            pyi_splash.close()
    except Exception:
        pass


def _unix_dialog(kind: str, message: str):
    """zenity / kdialog / xmessage: True (Yes / shown), False (No), None (nothing to show it with)."""
    import shutil
    import subprocess
    plain = message.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")    # (zenity reads markup)
    choices = {
        "question": (("zenity", ["--question", "--title=SaveSync", f"--text={plain}"]),
                     ("kdialog", ["--title", "SaveSync", "--yesno", message]),
                     ("xmessage", ["-center", "-buttons", "Yes:0,No:1", "-default", "Yes", message])),
        "warning": (("zenity", ["--warning", "--title=SaveSync", f"--text={plain}"]),
                    ("kdialog", ["--title", "SaveSync", "--sorry", message]),
                    ("xmessage", ["-center", message])),
    }[kind]
    for name, args in choices:
        path = shutil.which(name)
        if not path:
            continue
        try:
            return subprocess.run([path, *args], timeout=3600).returncode == 0
        except Exception:
            continue
    return None


def confirm(message: str):
    """A Yes/No question before Qt exists: True, False, or None when there is no way to ask it."""
    if sys.platform == "win32":
        import ctypes
        MB_YESNO, MB_ICONQUESTION, MB_SETFOREGROUND, MB_TOPMOST = 0x4, 0x20, 0x10000, 0x40000
        return ctypes.windll.user32.MessageBoxW(
            None, message, "SaveSync", MB_YESNO | MB_ICONQUESTION | MB_SETFOREGROUND | MB_TOPMOST) == 6
    return _unix_dialog("question", message)


def _give_up(message: str):
    """The running copy was asked to quit and is still there: say so, and end this launch."""
    close_splash()
    if sys.platform == "win32":
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, message, "SaveSync", 0x30 | 0x10000 | 0x40000)
    elif not _unix_dialog("warning", message):
        print(f"SaveSync: {message}", file=sys.stderr)
    sys.exit(1)


# ── Windows plumbing ────────────────────────────────────────────────────────────────────────────────────────────

def _k32():
    import ctypes
    from ctypes import wintypes as wt
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)      # (an instance of its own: these types stay here)
    k32.CreateFileW.restype = ctypes.c_void_p
    k32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD, wt.DWORD, ctypes.c_void_p]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.WaitNamedPipeW.argtypes = [wt.LPCWSTR, wt.DWORD]
    k32.PeekNamedPipe.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD),
                                  ctypes.POINTER(wt.DWORD), ctypes.POINTER(wt.DWORD)]
    k32.ReadFile.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
    k32.WriteFile.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
    k32.OpenMutexW.restype = ctypes.c_void_p
    k32.OpenMutexW.argtypes = [wt.DWORD, wt.BOOL, wt.LPCWSTR]
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    k32.WaitForSingleObject.restype = wt.DWORD
    k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, wt.DWORD]
    k32.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    k32.GetNamedPipeServerProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(wt.ULONG)]
    k32.QueryFullProcessImageNameW.argtypes = [ctypes.c_void_p, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
    return ctypes, wt, k32


_INVALID_HANDLE = (1 << 64) - 1 if sys.maxsize > 2 ** 32 else (1 << 32) - 1
_SQOS_IDENTIFICATION = 0x00100000 | 0x00010000     # (whoever serves the pipe may learn who knocked, never act as them)


def _pipe_path() -> str:
    return "\\\\.\\pipe\\" + show_name()


def _open_pipe(access: int):
    ctypes, wt, k32 = _k32()
    path = _pipe_path()
    h = k32.CreateFileW(path, access, 0, None, 3, _SQOS_IDENTIFICATION, None)      # (3: OPEN_EXISTING)
    if h in (None, _INVALID_HANDLE) and ctypes.get_last_error() == 231:              # ERROR_PIPE_BUSY
        k32.WaitNamedPipeW(path, 1000)
        h = k32.CreateFileW(path, access, 0, None, 3, _SQOS_IDENTIFICATION, None)
    return None if h in (None, _INVALID_HANDLE) else h


def _pipe_read_line(handle, deadline: float):
    """What arrives on *handle* up to a newline or *deadline*; and whether the other end has gone."""
    ctypes, wt, k32 = _k32()
    buf = b""
    avail = wt.DWORD(0)
    while b"\n" not in buf and len(buf) < 256 and time.monotonic() < deadline:
        if not k32.PeekNamedPipe(handle, None, 0, None, ctypes.byref(avail), None):
            return buf, True                       # (broken pipe: closed at the other end)
        if avail.value:
            chunk = ctypes.create_string_buffer(min(avail.value, 256))
            got = wt.DWORD(0)
            if not k32.ReadFile(handle, chunk, len(chunk), ctypes.byref(got), None):
                return buf, True
            buf += chunk.raw[:got.value]
            continue
        time.sleep(0.02)
    return buf, False


def _pipe_write(handle, data: bytes) -> bool:
    ctypes, wt, k32 = _k32()
    written = wt.DWORD(0)
    return bool(k32.WriteFile(handle, data, len(data), ctypes.byref(written), None)) and written.value == len(data)


def _wait_process_gone(pid: int, seconds: float) -> bool:
    if sys.platform == "win32":
        ctypes, wt, k32 = _k32()
        h = k32.OpenProcess(0x00100000, False, pid)        # SYNCHRONIZE
        if not h:
            return True                                    # (no such process any more)
        try:
            return k32.WaitForSingleObject(h, int(seconds * 1000)) == 0
        finally:
            k32.CloseHandle(h)
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except OSError:
            pass
        if _zombie(pid):
            return True                                    # (ended; its parent has not collected it yet)
        time.sleep(0.2)
    return False


def _zombie(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii", errors="replace") as f:
            return f.read().rsplit(")", 1)[1].split()[0] in ("Z", "X")
    except (OSError, IndexError):
        return False


# ── The request a launch sends ──────────────────────────────────────────────────────────────────────────────────

def request(command: str, timeout: float = 2.0):
    """Send *command* to the running copy. Its one-line answer; "" when something took the connection and answered
    nothing (a SaveSync from before this protocol: it takes any connection as "come to the front"); None when nothing
    is listening."""
    data = (command + "\n").encode("ascii")
    if sys.platform == "win32":
        ctypes, wt, k32 = _k32()
        h = _open_pipe(0x80000000 | 0x40000000)            # GENERIC_READ | GENERIC_WRITE
        if h is None:
            return None
        try:
            if not _pipe_write(h, data):
                return ""
            line, _gone = _pipe_read_line(h, time.monotonic() + timeout)
        finally:
            k32.CloseHandle(h)
        return line.decode("utf-8", "replace").strip() if b"\n" in line else ""
    import socket
    import tempfile
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        try:
            s.connect(os.path.join(tempfile.gettempdir(), show_name()))
        except OSError:
            return None
        buf = b""
        try:
            s.sendall(data)
            while b"\n" not in buf and len(buf) < 256:
                chunk = s.recv(256)
                if not chunk:
                    break
                buf += chunk
        except OSError:
            pass
        return buf.decode("utf-8", "replace").strip() if b"\n" in buf else ""
    finally:
        s.close()


def running_copy():
    """("current", version, pid) for a copy that answers; ("old", "", 0) for one that takes the connection without an
    answer; ("none", "", 0) when nothing is listening (yet)."""
    answer = request("version")
    if answer is None:
        return "none", "", 0
    m = re.fullmatch(r"SaveSync (\S+) (\d+)", answer or "")
    if not m:
        return "old", "", 0
    return "current", m.group(1), int(m.group(2))


# ── What the running copy does with a request (main.py serves the pipe/socket) ─────────────────────────────────────

def answer(line: bytes, version: str):
    """(reply, action) for a request line: action "quit", "show", or "" when the reply is all."""
    command = line.decode("ascii", "replace").strip().lower()
    if command == "version":
        return f"SaveSync {version} {os.getpid()}\n".encode("utf-8"), ""
    if command == "quit":
        return b"ok\n", "quit"
    return None, "show"


def serve_pipe_client(handle, version: str) -> str:
    """One client of the Windows show pipe, connected on *handle*: its request answered. The action it asks for -
    "show" for one that writes nothing (the ping of every SaveSync: connect, close), "quit", or ""."""
    line, gone = _pipe_read_line(handle, time.monotonic() + 1.0)
    if b"\n" not in line:
        return "show"
    reply, action = answer(line, version)
    if reply and _pipe_write(handle, reply):
        _pipe_read_line(handle, time.monotonic() + 1.0)     # (until the client has read it and closed)
    return action


# ── A launch that finds the lock taken ──────────────────────────────────────────────────────────────────────────

def take_over(wait_lock) -> bool:
    """The lock is held by another copy. True when this launch goes on in its place: it is a newer version, the user
    agreed, the copy that ran has ended and *wait_lock(seconds)* got the lock. False: the running copy stays (the caller
    brings it to the front, as before). A copy asked to quit that does not: a message, and this launch ends here.
    Anything unexpected is False - the behaviour from before this existed, never a launch that fails to start."""
    try:
        return _take_over(wait_lock)
    except Exception as e:
        _log_failure("take_over", e)
        return False


def clear_legacy() -> bool:
    """This launch holds the lock. Is a SaveSync from before it running all the same (1.5.3 or earlier: other lock
    names)? True when not, or when it was closed; False when the user keeps it (the caller ends this launch and brings
    it to the front). Anything unexpected is True: this launch starts, as it did before."""
    try:
        return _clear_legacy()
    except Exception as e:
        _log_failure("clear_legacy", e)
        return True


def _log_failure(what: str, e: Exception) -> None:
    import logging
    logging.getLogger(__name__).warning(f"instance hand-over ({what}) failed, carrying on as before: {e!r}")


def _take_over(wait_lock) -> bool:
    mine = app_version()
    state, theirs, pid = running_copy()
    if state == "old" and sys.platform != "win32" and _same_unix_lock():
        # 1.5.3 or earlier, holding the very lock this version uses (no XDG_RUNTIME_DIR): the user closes it.
        return _legacy_unix_wait(mine, wait_lock)
    if state != "current" or not is_newer(mine, theirs):
        return False
    if not confirm(text("app.handoff_newer_question", running=theirs, version=mine)):
        return False
    if request("quit") != "ok" or not _wait_process_gone(pid, WAIT_FOR_QUIT_S) or not wait_lock(5):
        _give_up(text("app.handoff_did_not_close"))
    return True


def _clear_legacy() -> bool:
    mine = app_version()
    if sys.platform == "win32":
        if not _legacy_windows_running():
            return True
        if not confirm(text("app.handoff_older_question", version=mine)):
            return False
        if not _close_legacy_windows():
            _give_up(text("app.handoff_did_not_close"))
        return True
    if _same_unix_lock() or not _legacy_unix_held():
        return True
    return _legacy_unix_wait(mine, lambda seconds: _wait_until(lambda: not _legacy_unix_held(), seconds))


def wait_mutex(handle, seconds: float) -> bool:
    """Ownership of the Windows mutex *handle* (one CreateMutexW returned with ERROR_ALREADY_EXISTS)."""
    ctypes, wt, k32 = _k32()
    return k32.WaitForSingleObject(handle, int(seconds * 1000)) in (0, 0x80)     # (0x80: abandoned - ours now)


def wait_flock(fh, seconds: float) -> bool:
    import fcntl

    def free():
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False
    return _wait_until(free, seconds)


def _wait_until(test, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while True:
        if test():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.2)


# ── 1.5.3 and earlier ───────────────────────────────────────────────────────────────────────────────────────────

def _legacy_windows_running() -> bool:
    """Its mutex is there - and is this user's: the old name has no user in it, the pipe beside it does."""
    ctypes, wt, k32 = _k32()
    h = k32.OpenMutexW(0x00100000, False, LEGACY_MUTEX_NAME)      # SYNCHRONIZE
    if not h:
        return False
    k32.CloseHandle(h)
    try:
        return show_name().lower() in (p.lower() for p in os.listdir("\\\\.\\pipe\\"))
    except OSError:
        return False


def _close_legacy_windows() -> bool:
    """WM_ENDSESSION to its windows, then - still there after LEGACY_GRACE_S - ended. True once it is gone."""
    ctypes, wt, k32 = _k32()
    pid = _pipe_server_pid()
    if not pid or not _looks_like_savesync(pid):
        return False
    # SYNCHRONIZE | PROCESS_TERMINATE | PROCESS_QUERY_LIMITED_INFORMATION
    hproc = k32.OpenProcess(0x00100000 | 0x0001 | 0x1000, False, pid)
    if not hproc:
        return False
    try:
        # Sent again every half second: a copy that sat in the tray with no window yet has one only once the
        # connection above has brought it up (Qt runs aboutToQuit once, however many arrive).
        deadline = time.monotonic() + LEGACY_GRACE_S
        while time.monotonic() < deadline:
            _post_end_session(pid)
            if k32.WaitForSingleObject(hproc, 500) == 0:
                return True
        k32.TerminateProcess(hproc, 0)
        return k32.WaitForSingleObject(hproc, 5000) == 0
    finally:
        k32.CloseHandle(hproc)


def _pipe_server_pid() -> int:
    """The process serving this user's show pipe (the real app: the bootloader's pid in the sentinel is its parent).
    The old copy takes the connection as "come to the front" - it is being closed anyway."""
    ctypes, wt, k32 = _k32()
    h = _open_pipe(0x80000000)                              # GENERIC_READ
    if h is None:
        return 0
    try:
        pid = wt.ULONG(0)
        return pid.value if k32.GetNamedPipeServerProcessId(h, ctypes.byref(pid)) else 0
    finally:
        k32.CloseHandle(h)


def _looks_like_savesync(pid: int) -> bool:
    """A SaveSync build, or the Python running it from source - never an unrelated program that took the pipe name."""
    ctypes, wt, k32 = _k32()
    h = k32.OpenProcess(0x1000, False, pid)                 # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    try:
        size = wt.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        if not k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return False
        name = os.path.basename(buf.value).lower()
        return "savesync" in name or name in ("python.exe", "pythonw.exe")
    finally:
        k32.CloseHandle(h)


def _post_end_session(pid: int) -> None:
    import ctypes
    from ctypes import wintypes as wt
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    proc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    user32.EnumWindows.argtypes = [proc, wt.LPARAM]
    user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]

    def each(hwnd, _):
        owner = wt.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid:
            user32.PostMessageW(hwnd, 0x0016, 1, 0)        # WM_ENDSESSION, the session IS ending
        return True
    user32.EnumWindows(proc(each), 0)


def _same_unix_lock() -> bool:
    return os.path.abspath(unix_lock_path()) == os.path.abspath(legacy_unix_lock_path())


def _legacy_unix_held() -> bool:
    """Someone holds the old lock file - this user's own file, never through a link."""
    try:
        fd = os.open(legacy_unix_lock_path(), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return False
    try:
        if hasattr(os, "getuid") and os.fstat(fd).st_uid != os.getuid():
            return False
        import fcntl
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _legacy_unix_wait(mine: str, wait_free) -> bool:
    """The user quits the old copy; this launch waits for it. False when they keep it, or nothing can ask them."""
    for _ in range(3):
        if not confirm(text("app.handoff_close_it_yourself", version=mine)):
            return False
        if wait_free(10):
            return True
    return False
