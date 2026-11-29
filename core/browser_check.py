"""
A web page behind an anti-bot check (Cloudflare's "Just a moment...", DDoS-Guard), passed by the user in their own
browser instead of being skipped.

The scraper meets the wall (webscrape._fetch_html_ex → is_wall) and asks page_through_browser(url) for the page:

  - in a search the user started (session()) the wall is noted and the page skipped, as it always was; the UI
    then offers "Verify manually" beside its error, with a 30-second countdown;
  - pressed, the search runs again in an approved session, and the page goes through the browser in two steps:
      1. the user passes the check in the browser - the default one, else the first one installed that SaveSync
         can drive (Chromium-based or Firefox-based) - opened as it is: no control port, so to the site it is a
         browser like any other (a browser being driven says so - navigator.webdriver - and the checks look at
         that). It runs on SaveSync's own profile, never the user's, and opens on SaveSync's start page: pass the
         check, sign in if you want what members only see, then close the window;
      2. the moment it closes, SaveSync opens that same profile again, unseen, with a control port on 127.0.0.1
         (DevTools for Chromium, WebDriver BiDi for Firefox), and reads the page with the clearance (and sign-in)
         the profile now holds - the same browser, address and user agent the check saw. Later walls of the same
         site go straight to step 2.
    Step 2 cannot be left out: reading the page in the window the user passed the check in would take a control
    port in that window, and so a browser that tells the site it is driven - or hiding that from the site.

Standard library only.
"""
import base64
import hashlib
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from contextlib import contextmanager

logger = logging.getLogger(__name__)

COUNTDOWN_S = 30          # "Verify manually": time enough to look up from something else
PASS_WAIT_S = 900           # step 1: the window is the user's - to pass the check, maybe sign in - until they close it
READ_WAIT_S = 30            # step 2: the page, past the check - or nothing
START_WAIT_S = 60           # a browser's control port opening (Firefox takes a while on a new profile)
_MAX_MESSAGE = 20 * 1024 * 1024

# What an anti-bot wall says about itself, near the top of the page. "challenge-platform" and "captcha" alone are NOT
# here: Cloudflare loads its challenge script on ordinary pages too (a site's home page that answers normally).
WALL_RE = re.compile(
    r"just a moment|_cf_chl_opt|cf-chl|ddos-guard|attention required|verify you are human|checking your browser"  # i18n-ignore (page text to match)
    r"|enable javascript and cookies to continue|are you a robot",  # i18n-ignore (page text to match)
    re.IGNORECASE,
)
_CHALLENGE_TITLE_RE = re.compile(
    r"just a moment|attention required|ddos-guard|checking your browser|verify you are human|security check"  # i18n-ignore (page text to match)
    r"|un momento|einen moment|un instant",  # i18n-ignore (page text to match)
    re.IGNORECASE,
)
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_READ_JS = ("JSON.stringify([document.readyState, document.title, location.href,"  # i18n-ignore (script)
            " document.documentElement.outerHTML])")  # i18n-ignore (script)


def is_wall(status: int, body: str, headers=None) -> bool:
    """An anti-bot wall rather than the page: Cloudflare's own answer (cf-mitigated: challenge), or a refusal
    (403/429/503) that says so near its top, or a page whose title is the check's. A bare 403 is not one."""
    try:
        if headers is not None and (headers.get("cf-mitigated") or "").strip().lower() == "challenge":
            return True
    except Exception:
        pass
    head = (body or "")[:6000]
    if status in (403, 429, 503) and WALL_RE.search(head):
        return True
    if 200 <= status < 300 and head:
        m = _TITLE_RE.search(head)
        return bool(m and _CHALLENGE_TITLE_RE.search(m.group(1)))
    return False


# ── Sessions: a search the user started, and whether they asked for the browser ─────────────────────────────────

class Session:
    """One search's dealings with anti-bot walls, held by the thread that runs it (the search layer is
    sequential). *approved*: the user pressed "Verify manually" for it - its walls go through the browser.
    Otherwise every wall met is noted in *walls* and skipped, as it always was, for the UI to offer the button.
    *owner*: the window the search runs in (opaque here)."""

    def __init__(self, approved: bool, owner=None):
        self.approved = approved
        self.owner = owner
        self.walls: list = []                # (site, url) met and skipped, in the order met
        self.failed: set = set()             # sites whose check was not passed in this session
        self.cancel = threading.Event()      # the search was stopped: every wait of it ends now

    @property
    def wall_sites(self) -> list:
        return list(dict.fromkeys(site for site, _url in self.walls))


_local = threading.local()
_state_lock = threading.Lock()
_browser_lock = threading.Lock()    # one browser at a time on the profile, whatever the session
_sessions: list = []                # every session open, on any thread
_choice = ("", "")                  # (kind, exe) of the browser in use
_passed: set = set()                # sites whose check was passed - the reader holds their clearance
_reader = None                      # step 2's browser, kept while any session is open
_passing = None                     # step 1's browser while it is open
_quitting = threading.Event()


@contextmanager
def session(approved: bool = False, owner=None):
    """A search the user started (see Session)."""
    s = Session(approved, owner)
    prev = getattr(_local, "session", None)
    _local.session = s
    with _state_lock:
        _sessions.append(s)
    try:
        yield s
    finally:
        _local.session = prev
        _end_session(s)


def current_session():
    """The search session this thread is running in (see session()), or None."""
    return getattr(_local, "session", None)


def _end_session(s: Session) -> None:
    global _reader
    with _state_lock:
        if s in _sessions:
            _sessions.remove(s)
        r = _reader if not _sessions else None
        if not _sessions:
            _reader = None
            _passed.clear()
    if r is not None:
        r.close()


def abort(s: Session = None) -> None:
    """Stop the waits of *s* (the batch search cancelled) - of every open session when None."""
    with _state_lock:
        targets = [s] if s is not None else list(_sessions)
    for x in targets:
        x.cancel.set()


def shutdown() -> None:
    """SaveSync is quitting: no browser of this left running - least of all one with its control port open."""
    global _reader
    _quitting.set()
    abort()
    with _state_lock:
        r, _reader = _reader, None
        p = _passing                     # (read under the lock it is set under: see _pass_check)
    if r is not None:
        r.close()
    if p is not None:
        _close_gracefully(p)


def clear_data() -> str:
    """Settings' "Clear SaveSync's browser data": SaveSync's own browser profiles deleted, for every kind of browser -
    the checks passed, the sign-ins, the cookies and history of the sites verified by hand. The user's own browser is
    never touched (profile_dir). What came of it:
      "cleared" - deleted;  "empty" - there was nothing to delete;
      "busy"    - a browser of this is open on them right now (a check being passed, a page being read): nothing done;
      "partial" - the checks passed and the sign-ins (the cookies) deleted, by the browser itself, but files of its
                  profile left: an antivirus may let no program but the browser into a profile it has used;
      "failed"  - some of it is left (a file held by another program, or the folder a link to another place)."""
    global _reader
    if not _browser_lock.acquire(blocking=False):
        return "busy"
    try:
        with _state_lock:                    # (a search still open goes through step 1 again: its clearance is gone)
            if _passing is not None:
                return "busy"
            r, _reader = _reader, None
            _passed.clear()
        if r is not None:
            r.close()
        base = os.path.dirname(profile_dir("chromium"))
        profiles = [profile_dir(kind) for kind in ("chromium", "firefox")]
        if not any(os.path.lexists(p) for p in profiles):
            return "empty"
        failed = partial = False
        for kind, prof in zip(("chromium", "firefox"), profiles):
            if not os.path.lexists(prof):
                continue
            if not _profile_safe(prof):
                failed = True                # (never through a link: only SaveSync's own folder is emptied)
                continue
            shutil.rmtree(prof, ignore_errors=True)
            if not os.path.lexists(prof):
                continue
            if _browser_forget(kind):
                partial = True
            else:
                failed = True
        try:
            os.unlink(_start_page_path(profiles[0]))
        except OSError:
            pass
        try:
            os.rmdir(base)                   # (only when nothing else is in it)
        except OSError:
            pass
        result = "failed" if failed else "partial" if partial else "cleared"
        logger.info(f"Anti-bot check: SaveSync's browser data - {result}")
        return result
    finally:
        _browser_lock.release()


def _browser_forget(kind: str) -> bool:
    """The cookies of SaveSync's *kind* profile - the checks passed, the sign-ins - and its cache deleted by the
    browser itself (out of sight, over its control port), for when the profile's files cannot be deleted from here:
    an antivirus may let no program but the browser into a browser profile once it has been used. Nothing is read
    from it. True when the browser said it was done."""
    exe = _choice[1] if _choice[0] == kind else ""
    if not exe:
        exe = find_browser(kind)[1]          # (a profile of a browser that is not the default one: that browser)
    if not exe:
        return False                         # (no browser of that kind here any more: nothing to ask)
    try:
        reader = _READERS[kind](exe)
    except Exception as e:
        logger.debug(f"Anti-bot check: the browser did not start to forget its cookies: {e}")
        return False
    try:
        if kind == "firefox":
            reader.ws.call("storage.deleteCookies", {}, timeout=15)
        else:
            targets = reader._targets() or []
            u = urllib.parse.urlsplit((targets[0] if targets else {}).get("webSocketDebuggerUrl", ""))
            with _Ws(u.port, u.path) as ws:
                ws.call("Network.clearBrowserCookies", {})
                ws.call("Network.clearBrowserCache", {})
        return True
    except Exception as e:
        logger.debug(f"Anti-bot check: the browser did not forget its cookies: {e}")
        return False
    finally:
        reader.close()


def _url_ok(url: str) -> bool:
    """A public web page - what the scraper itself may fetch (core.net: never this PC or the local network)."""
    try:
        if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
            return False
        from core.net import _not_public
        return not _not_public(url)
    except Exception:
        return False


def page_through_browser(url: str):
    """The page at *url* as the browser has it once the user is past its check - or None: outside a search the
    user started, a search they did not ask the browser for (the wall is noted for the button), no browser to use,
    the check not passed, the time up. See the module docstring."""
    s = getattr(_local, "session", None)
    if s is None or _quitting.is_set() or s.cancel.is_set() or not _url_ok(url):
        return None
    site = (urllib.parse.urlsplit(url).hostname or "").lower()
    if not s.approved:
        if (site, url) not in s.walls:
            s.walls.append((site, url))
            logger.info(f"Anti-bot check on {site}: page skipped - offered for a manual check")
        return None
    with _browser_lock:
        try:
            return _through_browser(url, site, s)
        except Exception as e:               # (the scraper calls this unguarded: a failure here skips the page alone)
            logger.info(f"Anti-bot check on {site}: failed ({type(e).__name__}) - skipped")
            logger.debug(f"Anti-bot check on {site}: {e}")
            s.failed.add(site)
            return None


def _through_browser(url: str, site: str, s: Session):
    global _choice
    if s.cancel.is_set() or site in s.failed:
        return None
    if not _choice[1]:
        _choice = find_browser()
        if not _choice[1]:
            logger.info("Anti-bot check: no browser to pass it in - skipped")
            s.failed.add(site)
            return None
    kind, exe = _choice
    if not _profile_safe(profile_dir(kind)):
        logger.info("Anti-bot check: SaveSync's browser profile folder is a link to another place - not used")
        s.failed.add(site)
        return None
    # Past this site's check already in a session still open: step 2 only. Not on the strength of a clearance left in
    # the profile by an earlier search: the user pressed "Verify manually" for this one, and the window is theirs -
    # to sign in, say (with a clearance still good the check passes at once, and they just close it).
    if site in _passed:
        html = _read(url, s)
        if html:
            return html
        return None                          # (this page is still behind it: skipped alone)
    if s.cancel.is_set():
        return None
    _close_reader()                          # (one browser at a time on the profile)
    how = _pass_check(kind, exe, url, site, s)
    logger.info(f"Anti-bot check on {site}: the user's window ended ({how})")
    if how in ("aborted", "cancelled"):
        s.failed.add(site)
        return None
    html = _read(url, s)
    if html:
        _passed.add(site)
        return html
    s.failed.add(site)
    logger.info(f"Anti-bot check on {site}: still behind it after the user's window - skipped")
    return None


def _close_reader() -> None:
    global _reader
    r, _reader = _reader, None
    if r is not None:
        r.close()


def _read(url: str, s: Session):
    """Step 2 for *url*: its HTML, or None."""
    global _reader
    kind, exe = _choice
    if not _url_ok(url):                     # (looked up again: step 1 may have taken minutes, the name moved since)
        logger.info("Anti-bot check: the address now leads to a local one - not read")
        return None
    for _attempt in (1, 2):
        if s.cancel.is_set() or _quitting.is_set():
            return None
        if _reader is not None and not _reader.alive():
            _close_reader()
        if _reader is None:
            try:
                _reader = _READERS[kind](exe)
            except _NotOurBrowser as e:
                logger.info(f"Anti-bot check: the browser did not start out of sight ({e})")
                return None
            except Exception as e:
                # (a profile left unusable - a browser killed while it updated it - would fail the same way every
                # time: it is SaveSync's own, so it starts afresh next time; only the remembered clearance is lost)
                prof = profile_dir(kind)
                if _profile_safe(prof):          # (never through a link: only SaveSync's own folder is emptied)
                    shutil.rmtree(prof, ignore_errors=True)
                logger.info(f"Anti-bot check: the browser did not start out of sight ({e}) - its profile reset")
                return None
        got = _reader.read(url, READ_WAIT_S, s.cancel)
        if got is _GONE:
            _close_reader()                  # (it ended under us: once more, then give up)
            continue
        if isinstance(got, str) and got:
            logger.info(f"Anti-bot check: page read out of sight ({urllib.parse.urlsplit(url).hostname})")
            return got
        return None
    return None


# ── Step 1: the browser as it is, the user's to close ─────────────────────────────────────────────────────────

def _start_page(prof: str, url: str, site: str) -> str:
    """The page the window opens on - SaveSync's own, beside the profile folder (not in it: once Firefox has used
    its profile, an antivirus may let no other program write there): what to do (pass the check; sign in if they
    want what members only see; close the window), and the way to *url* - a button, and by itself after a few
    seconds. The instructions cannot sit ON the site's page: that takes an extension or a control port, and a
    control port is what makes a browser tell the site it is being driven."""
    import html as _html
    from pathlib import Path
    from i18n import t, get_current_language
    e = _html.escape
    try:
        lang = re.sub(r"[^A-Za-z-]", "", get_current_language() or "") or "en"
    except Exception:
        lang = "en"
    # (inside <script>: "<", ">" and "&" as JSON escapes, so no text - a translation, a site's name - can close the
    # script element or open a comment in it; non-ASCII, U+2028 included, is escaped by json.dumps already)
    auto = (json.dumps(t("browser_check.start_auto", site=site, seconds="{seconds}"))
            .replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026"))
    page = (
        # (its language said: no browser offers to translate SaveSync's own page)
        f'<!doctype html><html lang="{lang}"><head><meta charset="utf-8">'  # i18n-ignore (HTML page skeleton)
        f'<title>{e(t("browser_check.start_title"))}</title>'
        '<style>'  # i18n-ignore (HTML page skeleton)
        'body{font-family:system-ui,sans-serif;max-width:640px;margin:8vh auto;padding:0 20px;'  # i18n-ignore (CSS)
        'line-height:1.55;color:#1f2328;background:#f6f8fa}'  # i18n-ignore (CSS)
        '@media(prefers-color-scheme:dark){body{color:#e6edf3;background:#161b22}}'  # i18n-ignore (CSS)
        'h1{font-size:1.35em}li{margin:.55em 0}'  # i18n-ignore (CSS)
        'a.go{display:inline-block;margin-top:1em;padding:.7em 1.4em;border-radius:8px;background:#2563eb;'  # i18n-ignore (CSS)
        'color:#fff;text-decoration:none;font-weight:600}.small{opacity:.7;font-size:.9em}'  # i18n-ignore (CSS)
        '</style></head><body>'  # i18n-ignore (HTML page skeleton)
        f'<h1>{e(t("browser_check.start_title"))}</h1>'
        f'<ol><li>{e(t("browser_check.start_step_check", site=site))}</li>'
        f'<li>{e(t("browser_check.start_step_login"))}</li>'
        f'<li><b>{e(t("browser_check.start_step_close"))}</b></li></ol>'
        f'<a class="go" id="go" href="{e(url, quote=True)}">{e(t("browser_check.start_go", site=site))}</a>'
        '<p class="small" id="auto"></p>'  # i18n-ignore (HTML page skeleton)
        f'<script>var n=10,a=document.getElementById("auto"),g=document.getElementById("go").href,m={auto};'
        '(function k(){if(n<=0){location.href=g;return}a.textContent=m.replace("{seconds}",n);n--;'  # i18n-ignore (script)
        'setTimeout(k,1000)})();</script></body></html>'  # i18n-ignore (script)
    )
    path = _start_page_path(prof)
    if not _write_in_profile(path, page, os.path.dirname(path)):
        raise OSError("the start page could not be written")
    return Path(path).as_uri()


def _start_page_path(prof: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(prof)), "savesync_start.html")


def _pass_check(kind: str, exe: str, url: str, site: str, s: Session) -> str:
    """The browser on SaveSync's profile, with no control port, open on its start page (_start_page) - until the
    user closes it ("closed": step 2 then reads the page at once, past the check, signed in if they did), the
    time is up ("timeout"), or the search stops ("aborted": the window closed by SaveSync). Closed means every
    process of it ended - or none of its windows left on screen, for a browser that stays on in the background."""
    global _passing
    prof = profile_dir(kind)
    _prepare_profile(kind, prof, exe)
    try:
        start = _start_page(prof, url, site)
    except Exception as e:
        logger.debug(f"Anti-bot check: start page not written ({e}) - straight to the site")
        start = url
    if kind == "chromium":
        # (no "translate this page?" bubble over the check: as in step 2 - nothing a site can see)
        args = [exe, f"--user-data-dir={prof}", "--no-first-run", "--no-default-browser-check",
                "--disable-features=Translate,TranslateUI", "--new-window", start]
    else:
        args = [exe, "-profile", prof, "-no-remote", "-new-instance", start]
    if _quitting.is_set():
        return "aborted"
    proc = _Proc(args, prof)
    # (under the lock shutdown() reads it under, after it sets _quitting: either shutdown() sees this browser and
    # closes it, or this sees SaveSync quitting and closes it itself - never one left open on the way out)
    with _state_lock:
        _passing = proc
        quitting = _quitting.is_set()
    logger.info(f"Anti-bot check on {site}: the browser opened ({kind}) - the user passes it, then closes it")
    try:
        if quitting:
            _close_gracefully(proc, kind, prof)
            return "aborted"
        started = time.monotonic()
        had_window = False
        windowless = 0
        while time.monotonic() - started < PASS_WAIT_S:
            if s.cancel.is_set() or _quitting.is_set():
                _close_gracefully(proc, kind, prof)
                return "aborted"
            if time.monotonic() - started > 2 and not proc.alive():
                return "closed"
            if sys.platform == "win32":
                shown = bool(_windows_of(proc))
                had_window = had_window or shown
                windowless = 0 if shown else windowless + 1
                if had_window and windowless >= 3:
                    _close_gracefully(proc, kind, prof)      # (its window closed, the browser stayed on: ended)
                    return "closed"
            s.cancel.wait(1.0)
        _close_gracefully(proc, kind, prof)
        return "timeout"
    finally:
        with _state_lock:
            _passing = None


# ── Step 2: the same profile, out of sight, with a control port ────────────────────────────────────────────────

_GONE = object()        # read(): the browser ended under the reader
_TIMED_OUT = object()   # read(): the page did not get past its check in time


class _NotOurBrowser(RuntimeError):
    """The reader's control port answers for some other program than the browser just started: nothing is wrong with
    the profile - never reset for it (_read)."""


class _ChromiumReader:
    """Chromium on SaveSync's profile with its DevTools port on 127.0.0.1, its window out of sight - not headless:
    a headless browser names itself in its user agent, and the clearance is bound to the one that passed."""

    kind = "chromium"

    def __init__(self, exe: str):
        self.profile = profile_dir("chromium")
        _prepare_profile("chromium", self.profile, exe)
        port_file = os.path.join(self.profile, "DevToolsActivePort")
        try:
            os.unlink(port_file)             # (one left by a browser that ended without cleaning up)
        except OSError:
            pass
        self.proc = _Proc([exe, f"--user-data-dir={self.profile}", "--remote-debugging-port=0", "--no-first-run",
                            "--no-default-browser-check", "--window-position=-32000,-32000",
                            # (no "translate this page?" bubble popping up on screen over whatever the user does)
                            "--disable-features=Translate,TranslateUI",
                            "--window-size=1280,900", "--new-window", "about:blank"], self.profile, hidden=True)
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # (127.0.0.1: never a proxy)
        deadline = time.monotonic() + START_WAIT_S
        port, path = 0, ""
        while time.monotonic() < deadline and self.proc.alive():
            try:
                with open(port_file, encoding="ascii") as f:
                    lines = f.read().split()
                if len(lines) >= 2 and lines[0].isdigit():
                    port, path = int(lines[0]), lines[1]
                    break
            except OSError:
                pass
            time.sleep(0.2)
        if not port:
            _kill_tree(self.proc)
            raise RuntimeError("its DevTools port did not open")
        self.port = port
        self.browser_path = path
        # (the port answers for THIS browser: the one it wrote in its file, under the address that names it - not a
        # file left over, nor another program that took the port in between)
        try:
            ws_url = (self._http("GET", "/json/version") or {}).get("webSocketDebuggerUrl", "")
            ours = urllib.parse.urlsplit(ws_url).path == path
        except Exception:
            ours = False
        if not ours:
            _kill_tree(self.proc)
            raise _NotOurBrowser("its DevTools port answers for another browser")
        _hide_windows(self.proc)

    def _http(self, method: str, path: str):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method=method)
        with self._opener.open(req, timeout=5) as r:
            return json.loads(r.read(_MAX_MESSAGE).decode("utf-8", "replace") or "null")

    def _targets(self):
        try:
            return [t for t in self._http("GET", "/json/list") if t.get("type") == "page"]
        except Exception:
            return None

    def alive(self) -> bool:
        return self.proc.alive() and self._targets() is not None

    def read(self, url: str, wait_s: float, abort_event):
        """*url* in the reader's one tab - navigated, never a new tab: opening one shows the browser's window."""
        targets = self._targets()
        if targets is None:
            return _GONE
        cur = targets[0] if targets else None
        if cur is None:
            try:
                cur = self._http("PUT", "/json/new?about:blank")
            except Exception as e:
                logger.debug(f"Anti-bot check: could not open a tab: {e}")
                return _GONE
            _hide_windows(self.proc)
        for extra in targets[1:]:
            try:
                self._http("GET", f"/json/close/{extra.get('id')}")
            except Exception:
                pass
        tid, ws_url = cur.get("id", ""), cur.get("webSocketDebuggerUrl", "")
        try:
            u = urllib.parse.urlsplit(ws_url)
            with _Ws(u.port, u.path) as ws:
                # (the page now in the tab is marked: what is read below is the NEW document, never this one)
                ws.call("Runtime.evaluate", {"expression": "window.__savesyncOld = 1", "returnByValue": True})  # i18n-ignore (script)
                ws.call("Page.navigate", {"url": url})
        except Exception as e:
            logger.debug(f"Anti-bot check: navigation failed: {e}")
            return _GONE
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            if abort_event.is_set():
                return None
            targets = self._targets()
            if not any(t.get("id") == tid for t in targets or []):
                return _GONE
            _hide_windows(self.proc)          # (whatever the browser pops up while the page loads)
            page = _page_from(self._evaluate(ws_url))
            if page is not None:
                return page
            abort_event.wait(1.0)
        return _TIMED_OUT

    @staticmethod
    def _evaluate(ws_url: str):
        try:
            u = urllib.parse.urlsplit(ws_url)
            if u.hostname not in ("127.0.0.1", "localhost"):
                return None
            with _Ws(u.port, u.path) as ws:
                r = ws.call("Runtime.evaluate", {"expression": "window.__savesyncOld === 1 ? 'null' : " + _READ_JS,
                                                 "returnByValue": True})
            return json.loads(((r or {}).get("result") or {}).get("value") or "null")
        except Exception as e:
            logger.debug(f"Anti-bot check: page not read yet: {e}")
            return None

    def close(self) -> None:
        # Its tabs closed first: the browser brings back the tabs it had when it last ended, and the next window of
        # this profile is the one the user is shown (step 1) - it would open beside SaveSync's page on the last page
        # read here, another game's maybe. With none left it opens on SaveSync's page alone.
        for target in self._targets() or []:
            try:
                self._http("GET", f"/json/close/{target.get('id')}")
            except Exception:
                pass
        deadline = time.monotonic() + 5      # (closing is asynchronous: the browser told to end only once they are)
        while time.monotonic() < deadline and self.proc.alive() and self._targets():
            time.sleep(0.2)
        try:
            with _Ws(self.port, self.browser_path, timeout=5) as ws:
                ws.call("Browser.close", {})
        except Exception:
            pass                             # (already on its way out: its last tab closed)
        _wait_ended(self.proc, "chromium", self.profile)


class _FirefoxReader:
    """Firefox on SaveSync's profile, headless (its user agent stays the ordinary one), read over WebDriver BiDi on
    127.0.0.1."""

    kind = "firefox"

    def __init__(self, exe: str):
        self.profile = profile_dir("firefox")
        _prepare_profile("firefox", self.profile, exe)
        # (port 0: Firefox takes a free one itself and says which - no port picked here that another program could
        # take before it does)
        self.proc = _Proc([exe, "-profile", self.profile, "-no-remote", "-new-instance", "-headless",
                           "--remote-debugging-port=0"], self.profile, stderr_pipe=True)
        port = _bidi_port(self.proc, START_WAIT_S)
        deadline = time.monotonic() + 10
        self.ws = None
        while port and time.monotonic() < deadline and self.ws is None:
            try:
                self.ws = _Ws(port, "/session", timeout=10)
            except OSError:
                time.sleep(0.3)
        if self.ws is None:
            _kill_tree(self.proc)
            raise RuntimeError("its WebDriver BiDi port did not open")
        try:
            self.ws.call("session.new", {"capabilities": {}})
            self.context = self.ws.call("browsingContext.getTree", {})["contexts"][0]["context"]
        except Exception:
            self.close()
            raise

    def alive(self) -> bool:
        try:
            self.ws.call("session.status", {}, timeout=5)
            return True
        except Exception:
            return False

    def read(self, url: str, wait_s: float, abort_event):
        try:
            self.ws.call("browsingContext.navigate", {"context": self.context, "url": url, "wait": "complete"},
                         timeout=wait_s)
        except socket.timeout:
            pass                             # (still loading: looked at below)
        except Exception as e:
            logger.debug(f"Anti-bot check: navigation failed: {e}")
            return _GONE
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            if abort_event.is_set():
                return None
            try:
                r = self.ws.call("script.evaluate", {"expression": _READ_JS, "target": {"context": self.context},
                                                     "awaitPromise": False}, timeout=15)
                got = json.loads(((r or {}).get("result") or {}).get("value") or "null")
            except socket.timeout:
                got = None
            except Exception:
                return _GONE
            page = _page_from(got)
            if page is not None:
                return page
            abort_event.wait(1.0)
        return _TIMED_OUT

    def close(self) -> None:
        try:
            if self.ws is not None:
                self.ws.call("browser.close", {}, timeout=5)
        except Exception:
            pass
        if self.ws is not None:
            self.ws.close()
        _wait_ended(self.proc, "firefox", self.profile)


_READERS = {"chromium": _ChromiumReader, "firefox": _FirefoxReader}

_BIDI_LISTENING_RE = re.compile(rb"WebDriver BiDi listening on ws://127\.0\.0\.1:(\d+)")


def _bidi_port(proc, wait_s: float) -> int:
    """The port the Firefox of *proc* says its WebDriver BiDi listens on (on 127.0.0.1 only), or 0. Read from what it
    writes to stderr - not from a file in its profile, which an antivirus may let no other program open - and that is
    read to the end, as long as the browser runs (a full pipe would stop it), and thrown away: never logged (page
    addresses go by in it)."""
    stream = proc.popen.stderr
    got = {}
    said = threading.Event()

    def drain():
        try:
            for line in stream:
                if "port" not in got:
                    m = _BIDI_LISTENING_RE.search(line)
                    if m:
                        got["port"] = int(m.group(1))
                        said.set()
        except (OSError, ValueError):
            pass
        finally:
            said.set()                       # (it ended without saying: no port)

    threading.Thread(target=drain, name="firefox-stderr", daemon=True).start()
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline and not said.wait(0.5):
        if not proc.alive():
            break
    return got.get("port", 0)


def _page_from(got):
    """The HTML once the page is the real one: loaded, its title not the check's, not a wall, still on the public
    web (a redirect into the local network is never read). Else None."""
    if not got or len(got) != 4:
        return None
    state, title, href, html = (str(x or "") for x in got)
    if not href.startswith(("http://", "https://")):
        return None                          # (a new tab: still about:blank, the page not even started)
    if state != "complete" or _CHALLENGE_TITLE_RE.search(title) or is_wall(200, html):
        return None
    if not _url_ok(href):
        logger.info("Anti-bot check: the page went to a local address - not read")
        return ""
    return html


# ── The browsers on this computer, and their profile ──────────────────────────────────────────────────────────
#
# Chromium-based ones are driven over DevTools, Firefox-based ones over WebDriver BiDi. Not Tor Browser nor Mullvad
# Browser: they are built to resist fingerprinting, and the checks turn them away; nor Safari, which has neither.

_CHROMIUM_EXES = {"brave.exe", "chrome.exe", "msedge.exe", "vivaldi.exe", "chromium.exe", "opera.exe",
                  "thorium.exe", "slimjet.exe", "iridium.exe"}
_FIREFOX_EXES = {"firefox.exe", "librewolf.exe", "waterfox.exe", "floorp.exe", "zen.exe"}
_CHROMIUM_NAMES = ("brave-browser", "brave-browser-beta", "brave-browser-nightly", "brave", "google-chrome",
                   "google-chrome-stable", "google-chrome-beta", "google-chrome-unstable", "chromium",
                   "chromium-browser", "ungoogled-chromium", "microsoft-edge", "microsoft-edge-stable",
                   "microsoft-edge-beta", "vivaldi", "vivaldi-stable", "opera", "opera-beta", "opera-developer",
                   "thorium-browser", "yandex-browser", "yandex-browser-stable")
_FIREFOX_NAMES = ("firefox", "firefox-esr", "librewolf", "waterfox", "floorp", "zen-browser", "zen")
_MAC_APPS = (("Brave Browser", "chromium"), ("Brave Browser Beta", "chromium"), ("Google Chrome", "chromium"),
             ("Google Chrome Beta", "chromium"), ("Google Chrome Canary", "chromium"), ("Microsoft Edge", "chromium"),
             ("Vivaldi", "chromium"), ("Chromium", "chromium"), ("Opera", "chromium"), ("Opera GX", "chromium"),
             ("Thorium", "chromium"), ("Yandex", "chromium"), ("Firefox", "firefox"), ("LibreWolf", "firefox"),
             ("Waterfox", "firefox"), ("Floorp", "firefox"), ("Zen", "firefox"), ("Zen Browser", "firefox"))
# Windows, where an installer puts them (relative to %ProgramFiles%, %ProgramFiles(x86)%, %LOCALAPPDATA%, the home
# folder): only looked at when neither the default browser nor the registered ones is usable.
_WINDOWS_PLACES = (
    r"BraveSoftware\Brave-Browser\Application\brave.exe", r"BraveSoftware\Brave-Browser-Beta\Application\brave.exe",
    r"BraveSoftware\Brave-Browser-Nightly\Application\brave.exe",
    r"Google\Chrome\Application\chrome.exe", r"Google\Chrome Beta\Application\chrome.exe",
    r"Google\Chrome Dev\Application\chrome.exe", r"Google\Chrome SxS\Application\chrome.exe",
    r"Microsoft\Edge\Application\msedge.exe", r"Microsoft\Edge Beta\Application\msedge.exe",
    r"Microsoft\Edge Dev\Application\msedge.exe",
    r"Vivaldi\Application\vivaldi.exe",
    r"Programs\Opera\opera.exe", r"Programs\Opera GX\opera.exe", r"Programs\Opera Air\opera.exe",
    r"Chromium\Application\chrome.exe", r"scoop\apps\ungoogled-chromium\current\chrome.exe",
    r"Thorium\Application\thorium.exe", r"Yandex\YandexBrowser\Application\browser.exe",
    r"CentBrowser\Application\chrome.exe",
    r"Mozilla Firefox\firefox.exe", r"LibreWolf\librewolf.exe", r"Waterfox\waterfox.exe",
    r"Ablaze Floorp\floorp.exe", r"Zen Browser\zen.exe",
)


def find_browser(kind: str = ""):
    """(kind, exe): the default browser when SaveSync can drive it, else the first one installed it can (Chromium
    ones before Firefox ones); ("", "") when none. With *kind* ("chromium", "firefox"): only a browser of that kind."""
    try:
        if sys.platform == "win32":
            return _windows_browser(kind)
        if sys.platform == "darwin":
            return _mac_browser(kind)
        return _unix_browser(kind)
    except Exception as e:
        logger.debug(f"Browser lookup failed: {e}")
        return "", ""


def _kind_of(exe: str) -> str:
    name, low = os.path.basename(exe).lower(), exe.lower()
    if "tor browser" in low or "torbrowser" in low or "mullvad" in low:
        return ""                            # (their firefox.exe is not one to use: see above)
    if name in _CHROMIUM_EXES or name in _CHROMIUM_NAMES:
        return "chromium"
    if name == "launcher.exe" and "opera" in low:           # (Opera's own name for itself in the registry)
        return "chromium"
    if name == "browser.exe" and "yandex" in low:
        return "chromium"
    if name in _FIREFOX_EXES or name in _FIREFOX_NAMES:
        return "firefox"
    return ""


def _windows_exe(cmd: str) -> str:
    """The program of a registered command - its own arguments ("--single-argument %1", "-osint -url %1") left
    behind; Opera's launcher.exe exchanged for the opera.exe beside it."""
    cmd = (cmd or "").strip()
    exe = cmd[1:].split('"', 1)[0] if cmd.startswith('"') else cmd.split(" ", 1)[0]
    if os.path.basename(exe).lower() == "launcher.exe":
        beside = os.path.join(os.path.dirname(exe), "opera.exe")
        if os.path.isfile(beside):
            exe = beside
    return exe


def _windows_browser(want: str = ""):
    import winreg

    def command(root, key):
        try:
            with winreg.OpenKey(root, key) as k:
                return str(winreg.QueryValueEx(k, "")[0])
        except OSError:
            return ""

    found = []
    # 1. the default browser
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\Shell\Associations"
                            r"\UrlAssociations\https\UserChoice") as k:
            prog = winreg.QueryValueEx(k, "ProgId")[0]
        found.append(_windows_exe(command(winreg.HKEY_CLASSES_ROOT, prog + r"\shell\open\command")))
    except OSError:
        pass
    # 2. every browser registered with Windows (Default apps lists them from here) - wherever it was installed
    registered = []
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(root, r"SOFTWARE\Clients\StartMenuInternet") as k:
                i = 0
                while True:
                    try:
                        sub = winreg.EnumKey(k, i)
                    except OSError:
                        break
                    i += 1
                    registered.append(_windows_exe(command(root, rf"SOFTWARE\Clients\StartMenuInternet\{sub}"
                                                                rf"\shell\open\command")))
        except OSError:
            pass
    found += sorted(registered, key=lambda e: _kind_of(e) != "chromium")
    # 3. where installers put them
    bases = [os.environ.get(v, "") for v in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA", "USERPROFILE")]
    found += [os.path.join(b, rel) for rel in _WINDOWS_PLACES for b in bases if b]
    for exe in found:
        kind = _kind_of(exe) if exe else ""
        if kind and (not want or kind == want) and _local_absolute(exe) and os.path.isfile(exe):
            return kind, exe
    return "", ""


def _local_absolute(path: str) -> bool:
    """A full path on a drive of this computer ("C:\\..."): never a bare name or a relative one (looked up in the
    current folder, whatever is there), nor a network share."""
    drive, _rest = os.path.splitdrive(path)
    return len(drive) == 2 and drive[1] == ":" and os.path.isabs(path)


def _unix_browser(want: str = ""):
    default = ""
    try:
        default = subprocess.run(["xdg-settings", "get", "default-web-browser"], capture_output=True, text=True,
                                 timeout=5, env=_child_env()).stdout.strip().lower()
    except Exception:
        pass
    stem = default[:-len(".desktop")] if default.endswith(".desktop") else default
    names = {"chromium": _CHROMIUM_NAMES, "firefox": _FIREFOX_NAMES}.get(want, _CHROMIUM_NAMES + _FIREFOX_NAMES)
    first = [n for n in (stem, stem.replace("-stable", "")) if n in names]
    for name in first + list(names):
        path = shutil.which(name)
        # (a full path only: an empty or "." entry in PATH has shutil.which answer "firefox" or "./firefox" - a
        # program of that name in whatever folder is current, which is not the browser)
        if path and os.path.isabs(path):
            return ("firefox" if name in _FIREFOX_NAMES else "chromium"), path
    return "", ""


def _mac_browser(want: str = ""):
    for app, kind in _MAC_APPS:
        if want and kind != want:
            continue
        folder = f"/Applications/{app}.app/Contents/MacOS"
        try:
            names = sorted(os.listdir(folder))
        except OSError:
            continue
        # (the program is named after the app - "Opera", "firefox", "librewolf": the one that matches, else the first)
        want = app.split()[0].lower()
        pick = next((n for n in names if n.lower().startswith(want)), names[0] if names else "")
        path = os.path.join(folder, pick)
        if pick and os.access(path, os.X_OK):
            return kind, path
    return "", ""


def profile_dir(kind: str) -> str:
    """SaveSync's own browser profile, one per kind of browser: on this machine only (never the roaming data
    folder - it grows), and never the user's."""
    home = os.path.expanduser("~")
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local")
    elif sys.platform == "darwin":
        base = os.path.join(home, "Library", "Caches")
    else:
        base = os.environ.get("XDG_CACHE_HOME") or os.path.join(home, ".cache")
    return os.path.join(base, "SaveSync", "browser_check", kind or "browser")


_FIREFOX_PREFS = (          # (a profile of SaveSync's: no welcome pages, no default-browser question)
    'user_pref("browser.shell.checkDefaultBrowser", false);',  # i18n-ignore (Firefox setting)
    'user_pref("browser.startup.homepage_override.mstone", "ignore");',  # i18n-ignore (Firefox setting)
    'user_pref("browser.aboutwelcome.enabled", false);',  # i18n-ignore (Firefox setting)
    'user_pref("datareporting.policy.dataSubmissionPolicyBypassNotification", true);',  # i18n-ignore (Firefox setting)
    'user_pref("toolkit.telemetry.reportingpolicy.firstRun", false);',  # i18n-ignore (Firefox setting)
    'user_pref("browser.tabs.warnOnClose", false);',  # i18n-ignore (Firefox setting)
    # (no "save this password?" panel: a sign-in is kept by its cookies, the password is never stored in this profile)
    'user_pref("signon.rememberSignons", false);',  # i18n-ignore (Firefox setting)
    # (no "translate this page?" panel over the check; translating is still there, from the address bar)
    'user_pref("browser.translations.automaticallyPopup", false);',  # i18n-ignore (Firefox setting)
    # (a browser closed by force - the fallback when it does not close - must not start the next time in front of a
    # "safe mode?" question or a restored session: out of sight, nobody could answer it)
    'user_pref("toolkit.startup.max_resumed_crashes", -1);',  # i18n-ignore (Firefox setting)
    'user_pref("browser.sessionstore.resume_from_crash", false);',  # i18n-ignore (Firefox setting)
)


def _profile_safe(prof: str) -> bool:
    """SaveSync's profile folder - and the browser_check folder it is in - real folders, neither a link (symbolic
    link, junction) to another place: the browser keeps clearances and sign-ins there, and a profile that will not
    start is emptied (_read). Folders not there yet are fine: _prepare_profile makes them."""
    p = os.path.abspath(prof)
    for _level in (1, 2):
        if os.path.islink(p) or _is_junction(p):
            return False
        p = os.path.dirname(p)
    return True


def _is_junction(path: str) -> bool:
    isjunction = getattr(os.path, "isjunction", None)         # (Python 3.12+)
    if isjunction is not None:
        return isjunction(path)
    try:
        return getattr(os.lstat(path), "st_reparse_tag", 0) == 0xA0000003     # IO_REPARSE_TAG_MOUNT_POINT
    except OSError:
        return False


def _prepare_profile(kind: str, prof: str, exe: str = "") -> None:
    if not _profile_safe(prof):
        raise OSError("the profile folder is a link to another place")
    if sys.platform == "win32":
        # (the folder inherits %LOCALAPPDATA%'s ACL, already this user's - and the system's - only. No mode: since
        # Python 3.12.4 a mode of 0o700 gives it an ACL of its own instead)
        os.makedirs(prof, exist_ok=True)
    else:
        # (this user's alone: makedirs' mode is cut by the umask, and an older version made it without one)
        os.makedirs(prof, mode=0o700, exist_ok=True)
        for folder in (prof, os.path.dirname(prof)):
            try:
                os.chmod(folder, 0o700)
            except OSError:
                pass
    deadline = time.monotonic() + 15
    while _profile_in_use(kind, prof) and time.monotonic() < deadline:
        time.sleep(0.3)                      # (the browser before it still closing)
    if kind == "firefox":
        # (written every time: a profile made by an earlier version gets them too. Not written - an antivirus that lets
        # only Firefox into a Firefox profile it has used, see clear_data - the profile keeps the ones it has)
        _write_in_profile(os.path.join(prof, "user.js"), "\n".join(_FIREFOX_PREFS) + "\n", prof)
    else:
        # Nothing over the window the user passes the check in: no "translate this page?" bubble (Brave offers it
        # whatever --disable-features says), no "save this password?" one - a sign-in is kept by its cookies, the
        # password never stored here - and Brave's product analytics off, so no notice about them across the top.
        # Set in SaveSync's own profile (never the user's) with the browser closed, all else in it kept.
        _merge_json_settings(os.path.join(prof, "Default", "Preferences"),
                             {"translate": {"enabled": False},
                              "credentials_enable_service": False, "credentials_enable_autosignin": False}, prof)
        if "brave" in os.path.basename(exe).lower():
            _merge_json_settings(os.path.join(prof, "Local State"),
                                 {"brave": {"p3a": {"enabled": False, "notice_acknowledged": True}}}, prof)


def _write_in_profile(path: str, text: str, top: str) -> bool:
    """*text* written to *path*, a file in SaveSync's own browser folder *top*, whole or not at all: to a new file of
    its own, put in its place - never written THROUGH a link left in its place, which is left alone, nor into a
    folder on the way that is a link to another place. True when written."""
    top = os.path.normcase(os.path.abspath(top))
    folder = os.path.abspath(os.path.dirname(path))
    probe = folder
    while True:                              # (from the file's folder up to *top*, both included)
        if os.path.islink(probe) or _is_junction(probe):
            return False
        parent = os.path.dirname(probe)
        if os.path.normcase(probe) == top or parent == probe:
            break
        probe = parent
    if os.path.islink(path) or _is_junction(path):
        return False
    tmp = ""
    try:
        os.makedirs(folder, exist_ok=True)
        # A new file, never one already there (nor a link): created exclusively under a random name. Not
        # tempfile.mkstemp: on Windows it takes a refusal (an antivirus that lets no other program into a profile a
        # browser has used) for a name taken, and tries the next one - 2^31 times, the CPU at full the while.
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        fd = -1
        for _attempt in range(3):
            name = os.path.join(folder, f".savesync-{os.urandom(6).hex()}")
            try:
                fd = os.open(name, flags, 0o600)
            except FileExistsError:
                continue                     # (that name taken: another - any other refusal is final)
            tmp = name
            break
        if fd < 0:
            return False
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
        return True
    except OSError as e:
        logger.debug(f"Anti-bot check: {os.path.basename(path)} not written: {e}")
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        return False


def _merge_json_settings(path: str, wanted: dict, top: str) -> None:
    """*wanted* ({section: {...: value}}) set in the browser's JSON settings file *path* (in SaveSync's browser folder
    *top*) - made when there is none, every other setting in it kept; left alone when it cannot be read (the browser
    only shows what it would), or when it is a link."""
    if os.path.islink(path) or _is_junction(path):
        return
    try:
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
    except FileNotFoundError:
        state = {}
    except (OSError, ValueError):
        return
    if not isinstance(state, dict):
        return

    def merge(into: dict, values: dict) -> bool:
        changed = False
        for key, value in values.items():
            if isinstance(value, dict):
                sub = into.get(key)
                if not isinstance(sub, dict):
                    sub = into[key] = {}
                    changed = True
                changed = merge(sub, value) or changed
            elif into.get(key) != value or type(into.get(key)) is not type(value):
                into[key] = value
                changed = True
        return changed

    if merge(state, wanted):
        _write_in_profile(path, json.dumps(state), top)


def _profile_in_use(kind: str, prof: str) -> bool:
    """A browser has the profile open: its lock file held (Windows), or its lock link naming a live process."""
    if sys.platform == "win32":
        if kind != "chromium":
            return False                     # (Firefox's parent.lock refuses access either way: see _Proc instead)
        lock = os.path.join(prof, "lockfile")
        if not os.path.exists(lock):
            return False
        try:
            fd = os.open(lock, os.O_RDWR)
        except PermissionError:
            return True
        except OSError:
            return False
        os.close(fd)
        return False
    lock = os.path.join(prof, "SingletonLock" if kind == "chromium" else "lock")
    try:
        target = os.readlink(lock)
    except OSError:
        return False
    m = re.search(r"[-+](\d+)$", target)
    if not m:
        return False
    try:
        os.kill(int(m.group(1)), 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True


# ── Processes ─────────────────────────────────────────────────────────────────────────────────────────────────

def _child_env() -> dict:
    """The environment for a browser of the system: without the libraries a frozen build or an AppImage points the
    loader at (core.resolvers._unbundled_env, what launching a game uses)."""
    try:
        from core.resolvers import _unbundled_env
        return _unbundled_env(os.environ)
    except Exception:
        return dict(os.environ)


def _spawn(args, hidden: bool = False, stderr_pipe: bool = False):
    kw = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
              stderr=subprocess.PIPE if stderr_pipe else subprocess.DEVNULL, env=_child_env())
    if sys.platform != "win32":
        kw["start_new_session"] = True       # (its own process group: closed as one)
    elif hidden:
        si = subprocess.STARTUPINFO()        # (its first window starts hidden: no flash, no taskbar button)
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0                   # SW_HIDE
        kw["startupinfo"] = si
    return subprocess.Popen(args, **kw)


class _Proc:
    """A browser SaveSync started on *profile*, with every process below it - alive while any of them is.

    Firefox's launcher starts the real browser handing on its OWN parent, SaveSync, and ends: that browser is no
    child of the process started here. It is taken in as one of SaveSync's children of the same program that was
    not there yet when this one started AND names this profile on its command line - never the user's own browser,
    which SaveSync also becomes the parent of when it opens a link while that browser is closed.

    Each process is known by its PID AND the moment it started (*born*): Windows hands an ended process's PID to the
    next one that starts, and a PID alone - still in the set, or the parent PID an unrelated process names - would
    have SaveSync close or end a process that is not this browser's (_process_tree)."""

    def __init__(self, args, profile: str = "", hidden: bool = False, stderr_pipe: bool = False):
        self.program = os.path.basename(args[0]).lower()
        self.mark = os.path.normcase(os.path.abspath(profile)) if profile else ""
        self.before = frozenset(_own_children(self.program)) if sys.platform == "win32" else frozenset()
        self.popen = _spawn(args, hidden, stderr_pipe)
        self.pid = self.popen.pid
        self.pids = frozenset({self.pid})
        # (the first process is held by self.popen - its PID is not given away while this lives - and every process
        # of this browser started after it)
        self.started = _created(self.pid) if sys.platform == "win32" else None
        self.born = {self.pid: self.started} if self.started is not None else {}

    def alive(self) -> bool:
        self.popen.poll()                    # (reaped: never a zombie counted as running)
        if sys.platform != "win32":
            try:
                os.killpg(self.pid, 0)
                return True
            except ProcessLookupError:
                return False
            except OSError:
                return True
        if self.started is None:
            return self.popen.poll() is None     # (when it started unknown: the one process held, nothing taken in)
        roots = dict(self.born)
        for p in _own_children(self.program):
            if p in self.before or p in roots or not self._names_profile(p):
                continue
            when = _created(p)
            if when is not None and when >= self.started:
                roots[p] = when
        self.born = _process_tree(roots)     # (replaced whole, as pids: other threads read them)
        self.pids = frozenset(self.born)
        return any(_pid_alive(p) for p in self.pids)

    def _names_profile(self, pid: int) -> bool:
        """*pid*'s command line names this browser's profile. Unreadable is a no: a process that cannot be told
        from the user's own browser is never taken in - and so never closed or ended with this one."""
        line = _command_line(pid)
        if line is None or not self.mark:
            return False
        return self.mark in os.path.normcase(line.replace('"', ""))

    def poll(self):
        return None if self.alive() else 0

    def wait(self, seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while self.alive():
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.3)
        return True


def _pid_alive(pid: int) -> bool:
    import ctypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    h = k32.OpenProcess(0x00100000, False, pid)            # SYNCHRONIZE
    if not h:
        return False
    try:
        return k32.WaitForSingleObject(h, 0) == 0x102      # WAIT_TIMEOUT: still running
    finally:
        k32.CloseHandle(h)


def _own_children(program: str) -> list:
    """The processes of *program* (an image name) whose parent is SaveSync itself."""
    mine = os.getpid()
    return [pid for pid, ppid, name in _snapshot() if ppid == mine and name == program]


def _command_line(pid: int):
    """A process's command line (Windows 8.1+, NtQueryInformationProcess), or None when it cannot be read."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes as wt
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        ntdll = ctypes.WinDLL("ntdll")
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        ntdll.NtQueryInformationProcess.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, wt.ULONG,
                                                    ctypes.POINTER(wt.ULONG)]
        h = k32.OpenProcess(0x1000, False, pid)              # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return None
        try:
            size = wt.ULONG(0)
            ntdll.NtQueryInformationProcess(h, 60, None, 0, ctypes.byref(size))   # ProcessCommandLineInformation
            if not size.value:
                return None
            buf = ctypes.create_string_buffer(size.value)
            if ntdll.NtQueryInformationProcess(h, 60, buf, size.value, ctypes.byref(size)) != 0:
                return None

            class _UnicodeString(ctypes.Structure):
                _fields_ = [("Length", wt.USHORT), ("MaximumLength", wt.USHORT), ("Buffer", ctypes.c_void_p)]
            us = _UnicodeString.from_buffer(buf)
            return ctypes.wstring_at(us.Buffer, us.Length // 2) if us.Buffer else None
        finally:
            k32.CloseHandle(h)
    except Exception:
        return None


def _snapshot() -> list:
    """(pid, parent pid, image name lower-cased) of every process (Windows)."""
    if sys.platform != "win32":
        return []
    import ctypes
    from ctypes import wintypes as wt

    class _Entry(ctypes.Structure):
        _fields_ = [("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
                    ("th32DefaultHeapID", ctypes.c_void_p), ("th32ModuleID", wt.DWORD), ("cntThreads", wt.DWORD),
                    ("th32ParentProcessID", wt.DWORD), ("pcPriClassBase", ctypes.c_long), ("dwFlags", wt.DWORD),
                    ("szExeFile", ctypes.c_wchar * 260)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    k32.Process32FirstW.argtypes = k32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_Entry)]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    snap = k32.CreateToolhelp32Snapshot(0x2, 0)          # TH32CS_SNAPPROCESS
    out = []
    try:
        e = _Entry()
        e.dwSize = ctypes.sizeof(_Entry)
        ok = k32.Process32FirstW(snap, ctypes.byref(e))
        while ok:
            out.append((e.th32ProcessID, e.th32ParentProcessID, e.szExeFile.lower()))
            ok = k32.Process32NextW(snap, ctypes.byref(e))
    finally:
        k32.CloseHandle(snap)
    return out


_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_PROCESS_TERMINATE = 0x0001


def _kernel32():
    import ctypes
    from ctypes import wintypes as wt
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    k32.GetProcessTimes.argtypes = [ctypes.c_void_p] + [ctypes.POINTER(wt.FILETIME)] * 4
    k32.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    return k32


def _started_at(k32, handle):
    """When the process behind *handle* started (a FILETIME, as a number), or None."""
    import ctypes
    from ctypes import wintypes as wt
    times = [wt.FILETIME() for _ in range(4)]       # creation, exit, kernel, user
    if not k32.GetProcessTimes(handle, *(ctypes.byref(x) for x in times)):
        return None
    return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime


def _created(pid: int, k32=None):
    """When the process *pid* started, or None: there is none, or it is not one this user may look at (Windows)."""
    if sys.platform != "win32" or not pid:
        return None
    try:
        k32 = k32 or _kernel32()
        h = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            return None
        try:
            return _started_at(k32, h)
        finally:
            k32.CloseHandle(h)
    except Exception:
        return None


def _process_tree(roots: dict) -> dict:
    """*roots* ({pid: when it started}) that are still those same processes, and every process below them - each
    one started after its parent: an unrelated process whose own parent ended long ago names a PID that may since
    have gone to one of these, and is no child of it. {pid: when it started} (Windows)."""
    if sys.platform != "win32":
        return dict(roots)
    k32 = _kernel32()
    children: dict = {}
    for pid, ppid, _name in _snapshot():
        if pid != ppid:
            children.setdefault(ppid, []).append(pid)
    out: dict = {}
    todo = [(p, when) for p, when in roots.items() if when is not None and _created(p, k32) == when]
    while todo:
        p, when = todo.pop()
        if p in out:
            continue
        out[p] = when
        for c in children.get(p, ()):
            if c not in out:
                c_when = _created(c, k32)
                if c_when is not None and c_when >= when:
                    todo.append((c, c_when))
    return out


def _processes_of(proc) -> dict:
    """{pid: when it started} of *proc*'s processes as they are now (Windows)."""
    if hasattr(proc, "alive"):
        proc.alive()                         # (its processes looked up afresh: the browser may be a new one)
        return dict(getattr(proc, "born", {}))
    return _process_tree({proc.pid: _created(proc.pid)})


def _windows_of(proc, visible_only: bool = True) -> list:
    """The top-level windows of *proc*'s processes (Windows)."""
    if sys.platform != "win32":
        return []
    import ctypes
    from ctypes import wintypes as wt
    pids = set(_processes_of(proc))
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    enum_proc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    user32.EnumWindows.argtypes = [enum_proc, wt.LPARAM]
    user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    user32.IsWindowVisible.argtypes = [wt.HWND]
    found = []

    def each(hwnd, _):
        owner = wt.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value in pids and (not visible_only or user32.IsWindowVisible(hwnd)):
            found.append(hwnd)
        return True
    user32.EnumWindows(enum_proc(each), 0)
    return found


def _hide_windows(proc) -> None:
    """Step 2 is unseen: any window of its browser that shows itself is hidden again (Windows; elsewhere it sits
    off the screen)."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes as wt
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
        for hwnd in _windows_of(proc):
            user32.ShowWindow(hwnd, 0)       # SW_HIDE
    except Exception as e:
        logger.debug(f"Anti-bot check: could not hide the reader's window: {e}")


def _close_gracefully(proc, kind: str = "", prof: str = "") -> None:
    """As if the user closed it: WM_CLOSE to its windows (Windows), SIGTERM to its group (elsewhere) - the browser
    writes its cookies on the way out. Ended for good if it is still there after a while."""
    try:
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes as wt
            pids = set(_processes_of(proc))
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            enum_proc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
            user32.EnumWindows.argtypes = [enum_proc, wt.LPARAM]
            user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
            user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
            user32.IsWindowVisible.argtypes = [wt.HWND]

            def each(hwnd, _):
                owner = wt.DWORD(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
                if owner.value in pids and user32.IsWindowVisible(hwnd):
                    user32.PostMessageW(hwnd, 0x0010, 0, 0)        # WM_CLOSE
                return True
            user32.EnumWindows(enum_proc(each), 0)
        else:
            import signal
            os.killpg(proc.pid, signal.SIGTERM)
    except Exception as e:
        logger.debug(f"Anti-bot check: could not close the browser politely: {e}")
    _wait_ended(proc, kind, prof)


def _wait_ended(proc, kind: str = "", prof: str = "", seconds: float = 15) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if proc.poll() is not None and not (prof and _profile_in_use(kind, prof)):
            return
        time.sleep(0.3)
    _kill_tree(proc)


def _kill_tree(proc) -> None:
    try:
        if sys.platform == "win32":
            k32 = _kernel32()
            # (the newest first - children before their parents; each one ended only if the handle opened is to the
            # very process looked up, started when it was: never one that has taken its PID since)
            for pid, when in sorted(_processes_of(proc).items(), key=lambda kv: kv[1], reverse=True):
                h = k32.OpenProcess(_PROCESS_TERMINATE | _PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
                if h:
                    try:
                        if _started_at(k32, h) == when:
                            k32.TerminateProcess(h, 1)
                    finally:
                        k32.CloseHandle(h)
            popen = getattr(proc, "popen", None)
            if popen is not None and popen.poll() is None:
                popen.kill()                     # (the first process, through the handle subprocess holds to it)
        else:
            import signal
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(5)
    except Exception:
        pass


# ── A minimal websocket client (DevTools, WebDriver BiDi), on 127.0.0.1 only ───────────────────────────────────

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _ws_frame(payload: bytes, opcode: int = 1) -> bytes:
    n = len(payload)
    head = bytes([0x80 | opcode])
    if n < 126:
        head += bytes([0x80 | n])
    elif n < 65536:
        head += bytes([0x80 | 126]) + n.to_bytes(2, "big")
    else:
        head += bytes([0x80 | 127]) + n.to_bytes(8, "big")
    mask = os.urandom(4)                         # (a client's frames are always masked)
    return head + mask + bytes(b ^ mask[i & 3] for i, b in enumerate(payload))


class _WsReader:
    def __init__(self, sock, pending: bytes):
        self.sock, self.buf = sock, pending

    def _exact(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise OSError("the browser closed the connection")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def message(self):
        parts, opcode, total = [], 0, 0
        while True:
            b1, b2 = self._exact(2)
            fin, op, n = b1 & 0x80, b1 & 0x0F, b2 & 0x7F
            if n == 126:
                n = int.from_bytes(self._exact(2), "big")
            elif n == 127:
                n = int.from_bytes(self._exact(8), "big")
            mask = self._exact(4) if b2 & 0x80 else b""
            total += n
            if total > _MAX_MESSAGE:
                raise OSError("message too large")
            data = self._exact(n)
            if mask:
                data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
            if op >= 8:                          # control frames: close, ping, pong
                if op in (8, 9):
                    return op, data
                continue
            if op:
                opcode = op
            parts.append(data)
            if fin:
                return opcode, b"".join(parts)


class _Ws:
    """One websocket to a browser's control port on 127.0.0.1: call() sends a command and returns its result."""

    def __init__(self, port: int, path: str, timeout: float = 15.0):
        if not port:
            raise OSError("no port")
        self.sock = socket.create_connection(("127.0.0.1", int(port)), timeout=timeout)
        self.timeout = timeout
        self.next_id = 0
        try:
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            self.sock.sendall((f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\n"
                               f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
                              .encode("ascii"))
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = self.sock.recv(4096)
                if not chunk or len(head) > 65536:
                    raise OSError("no websocket answer")
                head += chunk
            head, rest = head.split(b"\r\n\r\n", 1)
            accept = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode("ascii")).digest())
            if b" 101 " not in head.split(b"\r\n", 1)[0] or accept not in head:
                raise OSError("the websocket was refused")
            self.reader = _WsReader(self.sock, rest)
        except Exception:
            self.sock.close()
            raise

    def call(self, method: str, params: dict, timeout: float = None):
        self.next_id += 1
        mid = self.next_id
        self.sock.settimeout(timeout or self.timeout)
        self.sock.sendall(_ws_frame(json.dumps({"id": mid, "method": method, "params": params}).encode("utf-8")))
        while True:
            op, data = self.reader.message()
            if op == 8:
                raise OSError("the browser closed the connection")
            if op == 9:
                self.sock.sendall(_ws_frame(data, opcode=0xA))
                continue
            msg = json.loads(data.decode("utf-8", "replace"))
            if msg.get("id") != mid:
                continue                         # (an event, or an answer to an earlier call that timed out)
            if "error" in msg:
                raise OSError(str(msg.get("message") or msg.get("error"))[:200])
            return msg.get("result")

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
