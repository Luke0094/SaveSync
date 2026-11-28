"""
SaveSync - Shared UI helpers
Small utilities used by multiple pages, dialogs and widgets.
"""
import logging
import os
import platform
import subprocess
from collections import OrderedDict
from pathlib import Path
from typing import NamedTuple

import shiboken6 as sip
from PySide6.QtCore import QObject, QPoint, QThread, Qt, QTimer, Signal
from PySide6.QtGui import (
    QBrush, QColor, QCursor, QFontMetrics, QImage, QPainter, QPen, QPixmap,
    QPolygon,
)
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QLabel, QScrollArea, QSizePolicy, QStyle, QWidget,
)

logger = logging.getLogger(__name__)


class ScreenSignalMixin:
    """Screen add/remove/geometry tracking for frameless always-on-top
    widgets (overlay, blur modal).

    The subclass implements ``_on_screen_changed()`` (re-position/resize)
    and calls ``_connect_screen_changes()`` once after construction;
    ``_screen_signals_cleanup()`` (call it from cleanup/deleteLater)
    disconnects everything so no signal ever fires into a destroyed widget.
    """

    _SCREEN_SIGNALS = ("geometryChanged", "availableGeometryChanged")

    def _connect_screen_changes(self):
        app = QApplication.instance()
        if not app:
            return
        app.screenAdded.connect(self._on_screen_added)
        app.screenRemoved.connect(self._on_screen_removed)
        for screen in app.screens():
            self._connect_one_screen(screen)

    def _connect_one_screen(self, screen):
        for sig in self._SCREEN_SIGNALS:
            getattr(screen, sig).connect(self._on_screen_changed)

    def _disconnect_one_screen(self, screen):
        # Broad except: a removed QScreen may be a partially-deleted C++ object
        for sig in self._SCREEN_SIGNALS:
            try:
                getattr(screen, sig).disconnect(self._on_screen_changed)
            except (RuntimeError, TypeError, Exception):
                pass

    def _on_screen_added(self, screen):
        self._connect_one_screen(screen)
        self._on_screen_changed()

    def _on_screen_removed(self, screen):
        self._disconnect_one_screen(screen)
        self._on_screen_changed()

    def _screen_signals_cleanup(self):
        app = QApplication.instance()
        if not app:
            return
        try:
            app.screenAdded.disconnect(self._on_screen_added)
        except (RuntimeError, TypeError):
            pass
        try:
            app.screenRemoved.disconnect(self._on_screen_removed)
        except (RuntimeError, TypeError):
            pass
        for screen in app.screens():
            self._disconnect_one_screen(screen)

    def _on_screen_changed(self, *_args):
        raise NotImplementedError


def safe_widget(w) -> bool:
    """True if *w* still exists as a live C++ Qt object."""
    try:
        return w is not None and sip.isValid(w)
    except Exception:
        return w is not None


#: The interface font, in order of preference. Segoe UI is Windows',
#: SF Pro is macOS', and the three after them are what a Linux desktop
#: actually ships — GNOME installs Cantarell, Ubuntu installs Ubuntu, and
#: DejaVu Sans is on essentially every distribution. Named rather than
#: left to `sans-serif` because that resolves through fontconfig to
#: whatever the system decided, and the metrics differ enough to change
#: every measured width in the interface.
UI_FONT_STACK = ("Segoe UI", "SF Pro Display", "Inter", "Noto Sans",
                 "Cantarell", "Ubuntu", "DejaVu Sans")  # i18n-ignore (font name)
_ui_font_family_cache: list = []


def ui_font_family() -> str:
    """The first family from UI_FONT_STACK this machine actually has.

    Resolved once. QFont("Segoe UI") on Linux does not fail — it silently
    substitutes, and the substitute is chosen by fontconfig rather than by
    us, so a hardcoded family means a different typeface AND different
    metrics on every system that lacks it.
    """
    if _ui_font_family_cache:
        return _ui_font_family_cache[0]
    family = UI_FONT_STACK[-1]
    try:
        from PySide6.QtGui import QFontDatabase
        available = set(QFontDatabase.families())
        for candidate in UI_FONT_STACK:
            if candidate in available:
                family = candidate
                break
    except Exception:
        pass
    _ui_font_family_cache.append(family)
    return family


#: Openers to try on Unix, in order. xdg-open is the convention and is the
#: first choice; it is also a script from the xdg-utils package, which is
#: NOT installed everywhere — on a minimal system, in a container, in some
#: distributions' server images it simply is not there, and every
#: "open folder" button in the interface then does nothing at all with no
#: sign of why. The rest are what the desktops themselves ship.
_UNIX_OPENERS = (
    # The desktop's own file manager first. The generic openers delegate to
    # whatever is registered for inode/directory, and on a system where
    # nothing is — a minimal install, a container, a broken mimeapps.list —
    # `gio open` prints "failed to find default application" and STILL
    # exits 0, so the caller cannot even tell. Naming the managers means
    # the common case never depends on that registration being right.
    ("nautilus", ()),
    ("dolphin", ()),
    ("nemo", ()),
    ("thunar", ()),
    ("pcmanfm", ()),
    ("caja", ()),
    ("xdg-open", ()),
    ("gio", ("open",)),
    ("gnome-open", ()),
    ("kde-open5", ()),
    ("kde-open", ()),
    ("exo-open", ()),
)


#: The generic openers: they hand the folder to whatever the desktop has registered for it, so they only work when something is.
_GENERIC_OPENERS = frozenset({"xdg-open", "gio", "gnome-open", "kde-open5", "kde-open", "exo-open"})


def _directory_handler_registered() -> bool:
    """Is any program registered to open a folder? True when that cannot be told: the opener is then left to try.

    Without one the generic openers do nothing AND report success (``gio open`` prints "failed to find default application" and exits 0),
    which on a system with no file manager made every "open folder" button do nothing, silently."""
    import shutil as _shutil
    from core.resolvers import _unbundled_env
    env = dict(_unbundled_env(os.environ), LC_ALL="C", LANG="C")       # (the host's own tools: not with the AppImage's libraries)
    try:
        xdg_mime = _shutil.which("xdg-mime")
        if xdg_mime:
            out = subprocess.run([xdg_mime, "query", "default", "inode/directory"], capture_output=True, text=True, timeout=4, env=env).stdout
            return bool(out.strip())
        gio = _shutil.which("gio")
        if gio:
            out = subprocess.run([gio, "mime", "inode/directory"], capture_output=True, text=True, timeout=4, env=env).stdout
            return "Default application for" in out        # i18n-ignore (gio's own output, matched and never shown; not "No default applications for")
    except Exception:
        logger.debug("Could not ask for the folder handler", exc_info=True)
    return True


def _tell_no_file_manager(target) -> None:
    """Nothing here can open a folder: say so where the player can see it, and put the path on the clipboard so it is not lost."""
    logger.warning("Could not open '%s': no file manager is installed (or none is registered for folders). Install the file manager of your "
                   "desktop (Thunar, Nautilus, Dolphin...).", target)
    try:
        app = QApplication.instance()
        if app is None or QThread.currentThread() is not app.thread():
            return
        from i18n import t
        from ui.modal_helpers import warning_window_modal
        app.clipboard().setText(str(target))
        warning_window_modal(app.activeWindow(), t("core.open_folder_no_manager_title"), t("core.open_folder_no_manager", path=str(target)))
    except Exception:
        logger.debug("Could not show the no-file-manager notice", exc_info=True)


def open_web_page(url) -> bool:
    """Open *url* in the browser - when it is a web page (http/https) and nothing else. True when it was opened.

    The addresses SaveSync opens come from elsewhere: scraped store and wiki pages, an imported or synced
    configuration, a release feed. On Windows webbrowser hands anything that is not a web address to the shell as
    it is - file:, a share ("\\\\host@SSL\\dav\\x.hta"), search-ms:, Windows' own ms- handlers - which opens, or
    runs, whatever is there."""
    u = str(url or "").strip()
    if not u.lower().startswith(("http://", "https://")) or any(ord(c) < 32 for c in u):
        if u:
            logger.warning(f"Not opening {u!r}: not a web page")  # i18n-ignore (log text)
        return False
    import webbrowser
    webbrowser.open(u)
    return True


def windows_explorer() -> str:
    """Explorer by its full path in the Windows folder. A bare "explorer" is looked up the way CreateProcess looks
    up any name - the program's own folder and the current one come BEFORE the Windows folder - so a file called
    explorer.exe sitting next to SaveSync (a Downloads folder) would have been the one started."""
    root = os.environ.get("SystemRoot") or os.environ.get("windir") or r"C:\Windows"
    exe = os.path.join(root, "explorer.exe")
    return exe if os.path.isfile(exe) else "explorer.exe"


def open_in_file_manager(target) -> None:
    """Open a FOLDER in the system file manager - never a file.

    Given a file, its folder is shown with the file selected (reveal_in_file_manager). Handing a file to the shell
    (os.startfile, xdg-open, open) OPENS it with its program - and for a received "Save.exe", a .lnk or an .hta that
    is running it: an "Open folder" button must not be a "run this" button. A path that is not there is opened as
    the folder it would be in, when that one is."""
    try:
        p = Path(str(target))
        if not p.is_dir():
            if p.exists():
                reveal_in_file_manager(p)
                return
            if p.parent != p and p.parent.is_dir():
                target = p.parent
        if platform.system() == "Windows":
            os.startfile(str(target))       # (a folder: Explorer opens it)
            return
        if platform.system() == "Darwin":
            subprocess.Popen(["open", str(target)])
            return
        import shutil as _shutil
        from core.resolvers import _unbundled_env
        for name, prefix in _UNIX_OPENERS:
            path = _shutil.which(name)
            if not path:
                continue
            if name in _GENERIC_OPENERS and not _directory_handler_registered():
                continue
            subprocess.Popen([path, *prefix, str(target)], env=_unbundled_env(os.environ))
            return
        _tell_no_file_manager(target)
    except Exception as e:
        logger.warning(f"Could not open folder '{target}': {e}")


def reveal_in_file_manager(path) -> None:
    """Open the folder *path* is in with *path* selected, in the system file manager.

    On Windows that is ``explorer /select,"<path>"`` - the path in quotes inside ONE command line.
    Handed over as a list item (``["explorer", "/select," + path]``) the whole argument is quoted
    instead, which Explorer cannot read when the path has a space or a comma in it: it gives up and
    opens the user's Documents folder, whatever was asked for. On macOS Finder selects it (open -R);
    elsewhere the folder is opened (most file managers cannot select). Never the file itself: see
    open_in_file_manager."""
    try:
        target = Path(path)
        if platform.system() == "Windows":
            subprocess.Popen(f'"{windows_explorer()}" /select,"{target}"')
            return
        if platform.system() == "Darwin":
            subprocess.Popen(["open", "-R", str(target)])
            return
        if target.is_dir():
            open_in_file_manager(target)
        elif target.parent.is_dir():
            open_in_file_manager(target.parent)
    except Exception as e:
        logger.warning(f"Could not show '{path}': {e}")


def game_is_running() -> bool:
    """True while SaveSync is tracking a live game session.

    The one place this question is answered, because more than one thing acts
    on it — the overlay and every pin — and they must not disagree about when
    the pointer is SaveSync's business.
    """
    try:
        from core.monitor import get_monitor
        return bool(get_monitor().currently_playing())
    except Exception:
        return False


class _SoftwareCursor(QWidget):
    """Arrow drawn by us — survives games that blank the OS cursor every frame.

    ``ShowCursor`` / ``SetCursor`` are per-thread: Unity hiding the pointer in
    its own process cannot be undone from SaveSync. A tiny topmost, input-
    transparent window that follows ``QCursor.pos()`` is the reliable fallback.

    Size follows the screen's logical DPI (Windows display scaling) from a
    compact 96‑DPI baseline — slightly smaller than a classic system arrow.
    """

    # Design units at 96 DPI (compact); painted / sized with ``_scale``.
    _BASE_W, _BASE_H = 14, 20
    _BOX = 26                                  # the square every shape is drawn in (the arrow sits in its corner)
    _BASE_BODY = (
        (1, 1), (1, 14), (4, 11), (7, 18), (9, 17), (6, 10), (11, 10),
    )

    def __init__(self):
        super().__init__(None)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.WindowDoesNotAcceptFocus
            | Qt.WindowType.NoDropShadowWindowHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_X11DoNotAcceptFocus)
        self.setCursor(Qt.CursorShape.BlankCursor)
        self._scale = 1.0
        self._hotspot = QPoint(1, 1)
        self._kind = "arrow"
        self._apply_scale(self._dpi_scale())

    @staticmethod
    def _dpi_scale() -> float:
        screen = QApplication.screenAt(QCursor.pos())
        if screen is None:
            screen = QApplication.primaryScreen()
        if screen is None:
            return 1.0
        # logicalDotsPerInch tracks Windows per-monitor scaling; clamp so
        # 100% stays compact and 200%+ does not become a slab.
        return max(0.85, min(2.25, float(screen.logicalDotsPerInch()) / 96.0))

    def _apply_scale(self, scale: float) -> None:
        self._scale = scale
        side = max(14, round(self._BOX * scale))
        self.setFixedSize(side, side)
        self._place_hotspot()
        self.update()

    def _place_hotspot(self) -> None:
        s = self._scale
        if self._kind == "arrow":
            self._hotspot = QPoint(max(1, round(s)), max(1, round(s)))
        else:
            self._hotspot = QPoint(round(self._BOX / 2 * s), round(self._BOX / 2 * s))

    _KINDS = {
        Qt.CursorShape.IBeamCursor: "ibeam",
        Qt.CursorShape.PointingHandCursor: "hand", Qt.CursorShape.OpenHandCursor: "hand", Qt.CursorShape.ClosedHandCursor: "hand",
        Qt.CursorShape.SizeHorCursor: "h", Qt.CursorShape.SplitHCursor: "h",
        Qt.CursorShape.SizeVerCursor: "v", Qt.CursorShape.SplitVCursor: "v",
        Qt.CursorShape.SizeFDiagCursor: "fdiag", Qt.CursorShape.SizeBDiagCursor: "bdiag",
        Qt.CursorShape.SizeAllCursor: "all", Qt.CursorShape.ForbiddenCursor: "no", Qt.CursorShape.CrossCursor: "cross",
    }

    def set_shape(self, shape) -> None:
        """Draw the shape a widget asks for (a text field: the I-beam; a grip: the resize arrows). Over a game that has hidden the
        pointer the system's own is blanked (so that two are not drawn) and this one is all there is - an arrow only, whatever the
        widget under it asked for."""
        kind = self._KINDS.get(shape, "arrow")
        if kind != self._kind:
            self._kind = kind
            self._place_hotspot()
            self.update()

    def _shape_here(self):
        """The cursor shape of the widget of ours under the pointer; an arrow when it is over something that is not ours."""
        w = QApplication.widgetAt(QCursor.pos())
        if w is None:
            return Qt.CursorShape.ArrowCursor
        try:
            if w.window() is self:
                return {v: k for k, v in self._KINDS.items()}.get(self._kind, Qt.CursorShape.ArrowCursor)
            return w.cursor().shape()
        except RuntimeError:
            return Qt.CursorShape.ArrowCursor

    def _paint_shape(self, p, s: float) -> None:
        from PySide6.QtCore import QPointF, QRectF
        from PySide6.QtGui import QPolygonF
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.scale(s, s)
        dark, light = QColor(20, 20, 24), QColor(245, 245, 248)
        k = self._kind
        c = self._BOX / 2

        def lines(items, width_dark=3.2, width_light=1.4):
            for color, width in ((dark, width_dark), (light, width_light)):
                pen = QPen(color, width)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                p.setPen(pen)
                for x1, y1, x2, y2 in items:
                    p.drawLine(QPointF(x1, y1), QPointF(x2, y2))

        def shapes(draw_all):
            p.setPen(QPen(dark, 1.6))
            p.setBrush(QBrush(light))
            draw_all()
            p.setPen(Qt.PenStyle.NoPen)                  # (a second time, without the outline: where two shapes overlap)
            draw_all()

        double = QPolygonF([QPointF(x, y) for x, y in
                            ((2, 13), (8, 7), (8, 11), (18, 11), (18, 7), (24, 13), (18, 19), (18, 15), (8, 15), (8, 19))])
        if k == "ibeam":
            lines([(c, 5, c, 21), (9.5, 5, 16.5, 5), (9.5, 21, 16.5, 21)])
        elif k == "cross":
            lines([(c, 4, c, 22), (4, c, 22, c)])
        elif k == "no":
            for color, width in ((dark, 3.6), (light, 1.6)):
                p.setPen(QPen(color, width))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawEllipse(QPointF(c, c), 8, 8)
                p.drawLine(QPointF(7.4, 7.4), QPointF(18.6, 18.6))
        elif k == "hand":
            def draw_hand():
                p.drawRoundedRect(QRectF(10.5, 3, 4.5, 12), 2.2, 2.2)       # the finger
                p.drawRoundedRect(QRectF(7, 12, 12, 9.5), 2.5, 2.5)         # the palm
                p.drawRoundedRect(QRectF(4.5, 13, 4, 6.5), 2, 2)            # the thumb
            shapes(draw_hand)
        else:                                                              # h, v, fdiag, bdiag, all
            angles = {"h": [0], "v": [90], "fdiag": [45], "bdiag": [-45], "all": [0, 90]}.get(k, [0])

            def draw_arrows():
                for angle in angles:
                    p.save()
                    p.translate(c, c)
                    p.rotate(angle)
                    p.translate(-c, -c)
                    p.drawPolygon(double)
                    p.restore()
            shapes(draw_arrows)

    def paintEvent(self, _event):
        s = self._scale
        p = QPainter(self)
        if self._kind != "arrow":
            self._paint_shape(p, s)
            p.end()
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing, s >= 1.25)
        body = QPolygon([QPoint(round(x * s), round(y * s))
                         for x, y in self._BASE_BODY])
        p.setPen(QPen(QColor(20, 20, 24), max(1, round(s))))
        p.setBrush(QBrush(QColor(245, 245, 248)))
        p.drawPolygon(body)
        p.end()

    def showEvent(self, event):
        super().showEvent(event)
        if platform.system() == "Linux":
            # The flag above is not enough under every window manager. An empty X input shape is - but a window manager that frames the
            # window does so a moment after it is mapped and does not always carry the shape over to the frame, so it is set again then.
            self._x11_let_through()
            for delay in (30, 250):
                QTimer.singleShot(delay, self._x11_let_through)

    def _x11_let_through(self) -> None:
        try:
            if not self.isVisible():
                return
            from PySide6.QtGui import QGuiApplication
            if QGuiApplication.platformName() == "xcb":
                from ui.x11_fullscreen import make_input_transparent
                make_input_transparent(int(self.winId()))
        except RuntimeError:
            pass                                         # (the window was deleted in the meantime)
        except Exception:
            logger.debug("could not make the drawn arrow input-transparent", exc_info=True)

    def follow(self) -> None:
        scale = self._dpi_scale()
        if abs(scale - self._scale) > 0.04:
            self._apply_scale(scale)
        self.set_shape(self._shape_here())
        tip = QCursor.pos() - self._hotspot
        self.move(tip)
        if not self.isVisible():
            # A window made in the ordinary band takes a game out of exclusive fullscreen; this one is made like the
            # overlay's (see ui.win_band_hook) so the arrow can be drawn over such a game as well.
            from ui import win_band_hook
            with win_band_hook.band_windows():
                self.show()
        self.raise_()


class SystemCursor:
    """Free the mouse while a game is locking/hiding it — without drawing a
    second arrow when one is already there.

    Used from the hotkey overlay (``show_manual``) and pins, and only while a
    game is running. Most titles already show their own cursor; for those we
    only undo ``ClipCursor`` / capture so the pointer can reach our panel.
    The software arrow (and a blank Qt override) appear only when the OS
    cursor is actually hidden or null — immersive Unity-style hides.

    Holders are counted, not calls — the first hold starts the fight loop and
    the last release tears it down.
    """

    _raised = 0
    _holders: set = set()
    _observers: list = []
    _qt_override = False
    _IDC_ARROW = 32512
    _soft: QWidget | None = None
    _timer: QTimer | None = None

    @classmethod
    def hold(cls, key: str) -> None:
        """Keep the pointer usable until *key* lets go. Re-holding is harmless."""
        cls._holders.add(key)
        cls._raise()
        cls._ensure_timer()
        cls._notify()

    @classmethod
    def release(cls, key: str) -> None:
        cls._holders.discard(key)
        if not cls._holders:
            cls._stop_timer()
            cls._lower()
        cls._notify()

    @classmethod
    def release_all(cls) -> None:
        cls._holders.clear()
        cls._stop_timer()
        cls._lower()
        cls._notify()

    @classmethod
    def add_observer(cls, callback) -> None:
        """*callback()* is called whenever the pointer is taken or let go: what is on screen over a game may need to start or stop
        taking the mouse (a pin; see PinItem._apply_click_through)."""
        cls._observers.append(callback)

    @classmethod
    def _notify(cls) -> None:
        for callback in list(cls._observers):
            try:
                callback()
            except Exception:
                logger.debug("SystemCursor: an observer failed", exc_info=True)

    @classmethod
    def game_hides_cursor(cls) -> bool:
        """The game in front has hidden the OS cursor and nothing of ours holds the pointer: the player has no pointer to aim with,
        so what we show over the game must not take the mouse. (A game that shows its own cursor, or a view that was summoned and
        holds the pointer, is the other case.)"""
        if cls._holders:
            return False
        if cls._pointer_over_our_window():
            # Over a window of ours the cursor the system reports is OURS (the arrow our window asks for), whatever the game has
            # done - read there, "the game shows its cursor" would be true for as long as the pointer rests on a pin or a notice,
            # and what is on screen would never let the mouse through. The last answer taken over the game stands meanwhile.
            return cls._last_game_hides
        cls._last_game_hides = cls._os_cursor_hidden()
        return cls._last_game_hides

    _last_game_hides = True                  # (until the pointer has been seen over the game: the game keeps its mouse)

    @classmethod
    def pointer_hidden_by_game(cls) -> bool:
        """The OS cursor is hidden right now, read over a window that is not ours: the game in front plays with no
        pointer (exclusive or borderless fullscreen, or a window that hides it). False when it cannot be told -
        off Windows, or with the pointer resting on a window of ours, where the cursor shown is ours."""
        if platform.system() != "Windows" or cls._pointer_over_our_window():
            return False
        return cls._os_cursor_hidden()

    @classmethod
    def _pointer_over_our_window(cls) -> bool:
        if platform.system() != "Windows":
            return False
        try:
            import ctypes
            import os
            from ctypes import wintypes
            u = ctypes.WinDLL("user32", use_last_error=True)       # (its own function objects: the argument types set here are ours)
            u.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
            u.WindowFromPoint.argtypes = [wintypes.POINT]
            u.WindowFromPoint.restype = wintypes.HWND
            u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
            pt = wintypes.POINT()
            if not u.GetCursorPos(ctypes.byref(pt)):
                return False
            hwnd = u.WindowFromPoint(pt)
            if not hwnd:
                return False
            pid = wintypes.DWORD(0)
            u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            return int(pid.value) == os.getpid()
        except Exception:
            return False

    @classmethod
    def held_by(cls) -> set:
        return set(cls._holders)

    @classmethod
    def reassert(cls) -> None:
        """Undo clip/capture; draw a software arrow only if the OS one is gone.

        Safe to call from a short timer while any holder is active.
        """
        if not cls._holders:
            return
        # Windows: only draw when GetCursorInfo says the OS pointer is gone
        # (games that already show their own cursor keep it). Elsewhere there
        # is no equivalent probe — Proton/Wine can hide the pointer with no
        # Win32 API to ask — so a game running is the only evidence there is.
        #
        # "A game is running" is the condition, not "a holder is active".
        # Unconditional off Windows meant a second, hand-drawn arrow on top
        # of the perfectly good system one every time the overlay opened on
        # the desktop — two cursors, the drawn one sized from a DPI the
        # desktop is not using, which is what a giant cursor looks like.
        need_soft = platform.system() != "Windows" and game_is_running()
        if need_soft and platform.system() == "Linux":
            # On X11 (and XWayland) the pointer over a window is drawn from THAT window's cursor, whatever the game set on its own window.
            # Over SaveSync's windows the real arrow, I-beam and resize shapes are there by themselves, so a pointer of ours was only ever
            # a second one (with the game's own sprite and the desktop's, three) - and its window sat under the pointer, so a pin under it
            # could not be moved. A game that grabs the pointer outright is out of reach for either kind.
            try:
                from PySide6.QtGui import QGuiApplication
                if QGuiApplication.platformName() == "xcb":
                    need_soft = False
            except Exception:
                logger.debug("could not tell which windowing system this is", exc_info=True)
        if platform.system() == "Windows":
            try:
                import ctypes
                user32 = ctypes.windll.user32
                # ReleaseCapture: some Unity builds keep WM capture on their HWND
                # so the pointer never generates move events outside the game.
                if user32.GetCapture():
                    user32.ReleaseCapture()
                user32.ClipCursor(None)
                need_soft = cls._os_cursor_hidden()
                if need_soft:
                    user32.SetCursor(user32.LoadCursorW(None, cls._IDC_ARROW))
                    # Extra ShowCursor bumps are best-effort; soft arrow covers
                    # the case where the game re-hides from its own thread.
                    if not cls._cursor_showing():
                        for _ in range(16):
                            counter = user32.ShowCursor(True)
                            cls._raised += 1
                            if counter >= 0:
                                break
            except Exception as e:
                logger.debug(f"Could not reassert cursor freedom: {e}")
                need_soft = False
        cls._sync_soft(need_soft)

    @classmethod
    def _cursor_info(cls):
        """``(showing, hCursor)`` from GetCursorInfo, or ``None`` on failure."""
        if platform.system() != "Windows":
            return None
        try:
            import ctypes
            from ctypes import wintypes

            class CURSORINFO(ctypes.Structure):
                _fields_ = [
                    ("cbSize", wintypes.DWORD),
                    ("flags", wintypes.DWORD),
                    ("hCursor", wintypes.HANDLE),
                    ("ptScreenPos", wintypes.POINT),
                ]

            ci = CURSORINFO()
            ci.cbSize = ctypes.sizeof(ci)
            if not ctypes.windll.user32.GetCursorInfo(ctypes.byref(ci)):
                return None
            return (bool(ci.flags & 0x1), ci.hCursor)
        except Exception:
            return None

    @classmethod
    def _cursor_showing(cls) -> bool:
        info = cls._cursor_info()
        return bool(info and info[0])

    @classmethod
    def _os_cursor_hidden(cls) -> bool:
        """True when we should draw our own arrow (no usable OS cursor)."""
        info = cls._cursor_info()
        if info is None:
            return False
        showing, handle = info
        # Hidden entirely, or "showing" a NULL/blank hotspot.
        return (not showing) or (not handle)

    @classmethod
    def _ensure_timer(cls) -> None:
        """Own the fight loop so pins/overlay do not each need one."""
        app = QApplication.instance()
        if app is None:
            return
        if cls._timer is not None and sip.isValid(cls._timer):
            if not cls._timer.isActive():
                cls._timer.start()
            return
        t = QTimer(app)
        t.setInterval(16)
        t.timeout.connect(cls.reassert)
        cls._timer = t
        t.start()

    @classmethod
    def _stop_timer(cls) -> None:
        t = cls._timer
        if t is None or not sip.isValid(t):
            cls._timer = None
            return
        t.stop()

    @classmethod
    def _soft_cursor(cls) -> QWidget | None:
        app = QApplication.instance()
        if app is None:
            return None
        if cls._soft is not None and sip.isValid(cls._soft):
            return cls._soft
        cls._soft = _SoftwareCursor()
        return cls._soft

    @classmethod
    def _sync_soft(cls, need_soft: bool) -> None:
        """Show the drawn arrow only when the OS pointer is unusable."""
        if not need_soft:
            cls._hide_soft()
            cls._clear_qt_override()
            return
        try:
            app = QApplication.instance()
            if app is not None and not cls._qt_override:
                # Blank our widgets so we do not stack Qt arrow + soft arrow.
                app.setOverrideCursor(Qt.CursorShape.BlankCursor)
                cls._qt_override = True
            w = cls._soft_cursor()
            if w is None:
                return
            w.follow()
        except RuntimeError:
            cls._soft = None

    @classmethod
    def _hide_soft(cls) -> None:
        w = cls._soft
        if w is None or not sip.isValid(w):
            cls._soft = None
            return
        try:
            w.hide()
        except RuntimeError:
            cls._soft = None

    @classmethod
    def _clear_qt_override(cls) -> None:
        if not cls._qt_override:
            return
        try:
            app = QApplication.instance()
            if app is not None:
                app.restoreOverrideCursor()
        except Exception as e:
            logger.debug(f"Could not restore Qt override cursor: {e}")
        cls._qt_override = False

    @classmethod
    def _raise(cls) -> None:
        try:
            if platform.system() == "Windows":
                import ctypes
                user32 = ctypes.windll.user32
                if user32.GetCapture():
                    user32.ReleaseCapture()
                user32.ClipCursor(None)
            cls.reassert()
        except Exception as e:
            logger.debug(f"Could not raise the system cursor: {e}")

    @classmethod
    def _lower(cls) -> None:
        cls._hide_soft()
        cls._clear_qt_override()
        if not cls._raised:
            return
        try:
            import ctypes
            user32 = ctypes.windll.user32
            for _ in range(cls._raised):
                user32.ShowCursor(False)
        except Exception as e:
            logger.debug(f"Could not restore the system cursor: {e}")
        finally:
            cls._raised = 0


def above_foreground(hwnd: int) -> bool:
    """Whether *hwnd* really sits above the window that is in front.

    "I asked for topmost" and "I am on top" are different claims. A game in
    borderless fullscreen carries the always-on-top flag too, so both windows
    can hold it while only one of them is actually visible.
    """
    if platform.system() != "Windows":
        return True
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        user32.GetWindow.restype = wintypes.HWND
        user32.GetWindow.argtypes = [wintypes.HWND, ctypes.c_uint]
        user32.GetForegroundWindow.restype = wintypes.HWND
        front = user32.GetForegroundWindow()
        if not front or front == hwnd:
            return True
        walk = hwnd
        # Bounded: the chain is a few dozen windows on any real desktop, and
        # a loop that cannot end is worse than an answer of "no".
        for _ in range(500):
            walk = user32.GetWindow(walk, 2)          # GW_HWNDNEXT
            if not walk:
                return False
            if walk == front:
                return True
        return False
    except Exception as e:
        logger.debug(f"Could not read the window order: {e}")
        return True


# With SAVESYNC_TRACE=1 every attempt to put a window back on top says what
# it found and what it achieved. Read once: the check costs a name lookup
# rather than an environment read per round.
TRACE_Z = os.environ.get("SAVESYNC_TRACE") == "1"


def z_report(widget) -> str:
    """Where a window actually sits right now, in words, for the trace log.

    Used by the overlay and the pins alike, because they share the mechanism
    and therefore share its failure: both can hold the always-on-top flag and
    still be underneath a game that holds it too.
    """
    if platform.system() != "Windows":
        return "not Windows"  # i18n-ignore (trace text)
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetWindowLongW.restype = wintypes.DWORD
        user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        hwnd = int(widget.winId())
        front = user32.GetForegroundWindow()
        topmost = bool(user32.GetWindowLongW(hwnd, -20) & 0x00000008)
        name = ctypes.create_unicode_buffer(96)
        user32.GetWindowTextW(front, name, 96)
        return (f"topmost={topmost} above_foreground={above_foreground(hwnd)} "
                f"foreground={name.value[:48]!r}")
    except Exception as e:
        return f"z-order unreadable: {e}"


_tool_menus = None                       # menus shown as windows of their own (see note_tool_menu)


def note_tool_menu(menu) -> None:
    """A menu shown as a window of its own is no Qt popup, so Qt cannot say that it is open (popup_is_open asks Qt). Over a game in
    exclusive fullscreen the 📌 menu is one: a Qt popup takes the game to the desktop. It is listed here instead."""
    global _tool_menus
    import weakref
    if _tool_menus is None:
        _tool_menus = weakref.WeakSet()
    _tool_menus.add(menu)


def set_click_through(widget, on: bool) -> None:
    """WS_EX_TRANSPARENT on a layered window of ours: the mouse goes through it to what is under it (the game)."""
    if platform.system() != "Windows":
        return
    try:
        import ctypes
        user32 = ctypes.windll.user32
        hwnd = int(widget.winId())
        ex = user32.GetWindowLongW(hwnd, -20) & 0xFFFFFFFF
        want = (ex | 0x00000020) if on else (ex & ~0x00000020)
        if want != ex:
            user32.SetWindowLongW(hwnd, -20, ctypes.c_long(want - (1 << 32) if want >= (1 << 31) else want))
    except Exception:
        logger.debug("could not set whether the mouse goes through a window", exc_info=True)


def popup_is_open() -> bool:
    """Whether one of our own menus is up.

    Re-ordering a window to the top puts it over any menu that is open, and
    the overlay does that every second while the 📌 menu opens inside the
    overlay's own rectangle — so the menu you just asked for disappears
    behind it. Nothing needs raising while a menu is up: a menu is only ever
    open because the player is looking at SaveSync, not at the game.
    """
    try:
        from PySide6.QtWidgets import QApplication
        if QApplication.activePopupWidget() is not None:
            return True
    except Exception:
        return False
    for menu in list(_tool_menus or ()):
        try:
            if menu.isVisible():
                return True
        except RuntimeError:
            continue                     # (already deleted)
    return False


def force_topmost(widget) -> None:
    """Force a frameless always-on-top widget above all windows without
    stealing focus — shared by the overlay, the pins and the blur modal.

    - Windows: Win32 SetWindowPos with HWND_TOPMOST + NOACTIVATE, plus
      WS_EX_TOOLWINDOW so the widget never shows in taskbar/alt-tab.
    - Linux/macOS: Qt raise_() re-stacks the widget (X11 sends
      _NET_WM_STATE_ABOVE; on Wayland fullscreen it's a compositor no-op;
      macOS raises the NSWindow level).

    Asking for HWND_TOPMOST does nothing to a window that ALREADY carries the
    flag — and a borderless game carries it too. So the window keeps the flag,
    the request succeeds, and it stays underneath the game all the same; the
    trace showed exactly that, `topmost=True above_foreground=False` round
    after round. HWND_TOP is what re-orders it, and it does so from INSIDE
    the always-on-top group.

    Not by leaving the group and re-entering it, which was the first attempt:
    that works too, but for the moment it takes, the window is below
    everything. With an overlay on one timer and a pin on another, both
    stepping out and back in, the game — which never moves — ends up above
    both. Staying in the group throughout leaves no such moment.
    """
    if platform.system() == "Windows":
        try:
            import ctypes
            hwnd = int(widget.winId())
            user32 = ctypes.windll.user32
            SWP_NOSIZE = 0x0001
            SWP_NOMOVE = 0x0002
            SWP_NOACTIVATE = 0x0010
            SWP_NOOWNERZORDER = 0x0200
            HWND_TOPMOST = -1
            HWND_TOP = 0
            flags = SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE | SWP_NOOWNERZORDER
            user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, flags)
            if not above_foreground(hwnd):
                user32.SetWindowPos(hwnd, HWND_TOP, 0, 0, 0, 0, flags)
            extended_style = user32.GetWindowLongW(hwnd, -20)   # GWL_EXSTYLE
            user32.SetWindowLongW(hwnd, -20, extended_style | 0x00000080)  # WS_EX_TOOLWINDOW
        except Exception as e:
            logger.debug(f"force_topmost failed: {e}")
    else:
        try:
            from PySide6.QtCore import Qt
            if not (widget.windowFlags() & Qt.WindowType.WindowStaysOnTopHint):
                widget.setWindowFlags(widget.windowFlags() | Qt.WindowType.WindowStaysOnTopHint)
                if widget.isVisible():
                    widget.show()
            widget.raise_()
        except Exception:
            pass

def format_clock(seconds) -> str:
    """A running time as H:MM:SS ("0:07:05", "12:03:00"): the minutes and seconds always take two digits,
    so a counter that ticks every second keeps the width of the thing it sits in."""
    try:
        s = max(0, int(seconds))
    except (TypeError, ValueError):
        s = 0
    return f"{s // 3600}:{(s % 3600) // 60:02d}:{s % 60:02d}"


def system_idle_seconds() -> float:
    """Seconds since the last keyboard or mouse input ANYWHERE on this machine.

    Machine-wide on purpose, not app-wide: the question being asked is "is the
    person here", and someone typing in another program is just as present as
    someone typing in SaveSync. Returns -1.0 where the platform cannot say, so
    callers can tell "not idle" from "no idea" and fall back rather than
    treating an unknown as an answer.
    """
    if platform.system() != "Windows":
        return -1.0
    try:
        import ctypes
        from ctypes import wintypes

        class _LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

        info = _LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(info)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
            return -1.0
        ctypes.windll.kernel32.GetTickCount.restype = wintypes.DWORD
        now = ctypes.windll.kernel32.GetTickCount()
        # Both are 32-bit millisecond counters that wrap every ~49 days.
        # Masking the difference back to 32 bits makes the wrap cancel out
        # instead of producing a wildly negative idle time once a month.
        return ((now - info.dwTime) & 0xFFFFFFFF) / 1000.0
    except Exception:
        return -1.0


def force_foreground(widget) -> None:
    """Put *widget*'s window in front of everything and give it focus.

    raise_() plus activateWindow() is the portable half and is all that is
    needed while the app already owns the foreground. It is NOT enough for
    the two moments that matter here — coming back from the tray when a game
    exits, and a second launch handing over to the running instance —
    because in both the request comes from a process that does not currently
    own the foreground, and Windows answers those by flashing the taskbar
    button instead of raising the window. The result was finding SaveSync
    behind whatever had been left open.

    Two mechanisms, both deliberately transient:

    - a topmost/not-topmost round trip, which reorders the window without
      leaving WindowStaysOnTopHint on it. Pinning a window above everything
      permanently is a different behaviour, and not one anybody asked for;
    - AttachThreadInput to the thread that owns the foreground for the
      duration of one SetForegroundWindow call. That call obeys a process
      already sharing the foreground queue, which is exactly what attaching
      arranges, and detaching immediately puts the input queues back.

    Safe to call on any platform and at any time — everything below is
    best-effort and a failure leaves the portable half already done.
    """
    if widget is None:
        return
    # A window of the higher band (the application opened over a game in exclusive fullscreen, a dialog made for it) never takes the
    # foreground: taking it is what takes the game to the desktop. MainWindow.show() ended with this call - the log of a real game
    # shows "ACTIVATED MainWindow" 0.2 s after Open App, and the game lost the front at that moment.
    try:
        if platform.system() == "Windows" and widget.windowHandle() is not None:
            from ui import win_band_hook
            if win_band_hook.installed() and win_band_hook.window_band(int(widget.winId())) == win_band_hook.BAND_SYSTEM_TOOLS:
                return
    except Exception:
        pass
    try:
        widget.raise_()
        widget.activateWindow()
    except RuntimeError:
        return
    if platform.system() != "Windows":
        return
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetWindowThreadProcessId.argtypes = [
            wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.SetWindowPos.argtypes = [
            wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, wintypes.UINT]
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]

        hwnd = wintypes.HWND(int(widget.winId()))
        HWND_TOPMOST, HWND_NOTOPMOST = wintypes.HWND(-1), wintypes.HWND(-2)
        # NOMOVE|NOSIZE|NOACTIVATE — reorder only, do not touch geometry.
        swp = 0x0002 | 0x0001 | 0x0010
        user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, swp)
        user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, swp)

        fg = user32.GetForegroundWindow()
        fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
        own_tid = ctypes.windll.kernel32.GetCurrentThreadId()
        attached = False
        if fg_tid and fg_tid != own_tid:
            attached = bool(user32.AttachThreadInput(fg_tid, own_tid, True))
        try:
            user32.SetForegroundWindow(hwnd)
        finally:
            if attached:
                user32.AttachThreadInput(fg_tid, own_tid, False)
    except Exception:
        logger.debug("could not force the window to the foreground",
                     exc_info=True)


def _set_x11_dark_frame(widget, dark: bool | None = None) -> None:
    """Ask an X11 window manager for a dark decoration on *widget*.

    ``_GTK_THEME_VARIANT`` is the only cross-desktop way to say it: GTK
    reads it, and the managers built on GTK draw their title bar from it.
    Set before the window is mapped where possible, so the frame is never
    drawn light first.
    """
    if platform.system() == "Windows":
        return
    try:
        if dark is None:
            from ui.styles.theme import get_theme_manager
            dark = get_theme_manager().is_dark()
        from PySide6.QtGui import QGuiApplication
        # Qt 6: QNativeInterface.QX11Application (platformNativeInterface() is gone - it raised here on every window, so on Linux no window
        # ever asked for a dark frame). Under a Wayland platform the interface has no display(): nothing to do.
        app = QGuiApplication.instance()
        native = app.nativeInterface() if app is not None else None
        get_display = getattr(native, "display", None)
        if get_display is None:
            return
        import ctypes
        import ctypes.util
        name = ctypes.util.find_library("X11")
        if not name:
            return
        xlib = ctypes.cdll.LoadLibrary(name)
        xlib.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        xlib.XInternAtom.restype = ctypes.c_ulong
        xlib.XChangeProperty.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_int, ctypes.c_int,
                                         ctypes.c_char_p, ctypes.c_int]
        xlib.XFlush.argtypes = [ctypes.c_void_p]
        display = get_display()
        if not display:
            return
        display = ctypes.c_void_p(int(display))
        window = int(widget.winId())
        if not window:
            return
        prop = xlib.XInternAtom(display, b"_GTK_THEME_VARIANT", False)
        utf8 = xlib.XInternAtom(display, b"UTF8_STRING", False)
        value = b"dark" if dark else b"light"
        buf = ctypes.create_string_buffer(value)
        xlib.XChangeProperty(display, window, prop, utf8, 8, 0,  # PropModeReplace
                             buf, len(value))
        xlib.XFlush(display)
    except Exception:
        logger.debug("Could not ask the window manager for a dark frame",
                     exc_info=True)


def set_dark_title_bar(widget, dark: bool | None = None) -> None:
    """Make the window's own frame follow the theme.

    Two mechanisms for one intent. Windows has DWM attributes; X11 has a
    property, ``_GTK_THEME_VARIANT``, which is what GTK-based window
    managers (GNOME/Mutter, XFWM, Cinnamon) read to decide whether to draw
    a dark title bar. Neither is a stylesheet's business — the frame is
    drawn by the system, not by the application, which is why a dark
    application kept a pale bar and border around it on Linux.

    A manager that does not read the property simply keeps its own
    decoration; nothing here can fail loudly.
    """
    if platform.system() != "Windows":
        _set_x11_dark_frame(widget, dark)
        return
    try:
        if dark is None:
            from ui.styles.theme import get_theme_manager
            dark = get_theme_manager().is_dark()
        import ctypes
        hwnd = int(widget.winId())
        DWMWA_USE_IMMERSIVE_DARK_MODE = 20
        DWMWA_USE_IMMERSIVE_DARK_MODE_OLD = 19
        DWMWA_CAPTION_COLOR = 35
        DWMWA_TEXT_COLOR = 36
        val = ctypes.c_int(1 if dark else 0)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE, ctypes.byref(val), ctypes.sizeof(val)
        )
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE_OLD, ctypes.byref(val), ctypes.sizeof(val)
        )
        if dark:
            caption_color = ctypes.c_uint32(0x00181818)
            text_color = ctypes.c_uint32(0x00FFFFFF)
            bg_rgb = 0x00121212
        else:
            caption_color = ctypes.c_uint32(0x00F6F6F6)
            text_color = ctypes.c_uint32(0x001A1A1A)
            bg_rgb = 0x00FAFAFA
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            hwnd, DWMWA_CAPTION_COLOR, ctypes.byref(caption_color), ctypes.sizeof(caption_color)
        )
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            hwnd, DWMWA_TEXT_COLOR, ctypes.byref(text_color), ctypes.sizeof(text_color)
        )
        # Seed Win32 background class brush so initial HWND frame paint matches dark/light theme
        frame_brush = ctypes.windll.gdi32.CreateSolidBrush(bg_rgb)
        if frame_brush:
            if ctypes.sizeof(ctypes.c_void_p) == 8:
                ctypes.windll.user32.SetClassLongPtrW(hwnd, -10, ctypes.c_void_p(frame_brush))
            else:
                ctypes.windll.user32.SetClassLongW(hwnd, -10, ctypes.c_long(frame_brush))
    except Exception:
        pass



def load_pixmap_any(path: str) -> QPixmap:
    """QPixmap(path) with a PIL fallback for formats Qt has no plugin for
    (notably .avif — decoded via pillow-avif-plugin). Returns a null pixmap
    when neither decoder can read the file."""
    px = QPixmap(path)
    if not px.isNull():
        return px
    try:
        try:
            import pillow_avif  # noqa: F401 — registers the AVIF codec in PIL
        except ImportError:
            pass
        from PIL import Image as _PILImage
        from ui.image_cache import limit_pillow_pixels
        limit_pillow_pixels(_PILImage)
        pil_img = _PILImage.open(path)
        if pil_img.mode != "RGBA":
            pil_img = pil_img.convert("RGBA")
        w, h = pil_img.size
        data = pil_img.tobytes("raw", "RGBA")
        qimg = QImage(data, w, h, QImage.Format_RGBA8888)
        px = QPixmap.fromImage(qimg)
    except Exception as e:
        logger.debug(f"PIL fallback failed for '{path}': {e}")
    return px


# Decoded images, kept so that going back to one costs nothing.
#
# Decoding is what the wait is: measured on this library, a large cover takes
# 342–487 ms to decode and 13–17 ms to scale, so re-reading a picture the
# viewer has already shown is nearly all of the delay for none of the work.
# Held as a small ring rather than a big one because these are whole
# uncompressed images — see viewer_pixmap for the size they are held at.
_VIEW_CACHE: "OrderedDict[tuple, QPixmap]" = OrderedDict()
# Bounded in BYTES, not in pictures: one of these is as big as the screen —
# 33 MB at 4K — so a count that looked modest would be a quarter of a
# gigabyte. This holds roughly the last five, which is what browsing back and
# forth actually touches.
_VIEW_CACHE_BYTES = 192 * 1024 * 1024


def clear_view_cache() -> None:
    """Release every decoded viewer image (up to 192 MB of full-screen
    pictures) and thumbnail cache."""
    _VIEW_CACHE.clear()
    _THUMB_CACHE.clear()


_WIN_TRIM = None       # (GetCurrentProcess, EmptyWorkingSet, SetProcessWorkingSetSize)


def _win_trim_fns():
    """Resolve the working-set APIs ONCE, with their signatures declared.

    Declaring them is the whole point, not tidiness. ctypes defaults every
    undeclared restype/argtype to a 32-bit C int, so
    ``windll.kernel32.GetCurrentProcess()`` handed back the process pseudo-
    handle 0xFFFFFFFFFFFFFFFF truncated to the Python int -1, and passing
    that on marshalled a 32-bit argument into a function expecting a 64-bit
    HANDLE. On 64-bit Windows — every shipped build — EmptyWorkingSet
    therefore returned FALSE and trimmed nothing, and the bare ``except:
    pass`` around it meant nothing ever said so.

    Everything above this line frees Python objects; this is the only step
    that hands the pages back to the OS, so with it failing the process RSS
    simply never went down: not on the Panoramica refresh, not on the idle
    sweep, not after a game exited. Measured on a 112 MB working set, a
    correctly-declared call takes it to 1.3 MB.
    """
    global _WIN_TRIM
    if _WIN_TRIM is None:
        import ctypes
        import ctypes.wintypes as wt
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        k32.GetCurrentProcess.argtypes = []
        k32.GetCurrentProcess.restype = wt.HANDLE
        psapi.EmptyWorkingSet.argtypes = [wt.HANDLE]
        psapi.EmptyWorkingSet.restype = wt.BOOL
        k32.SetProcessWorkingSetSize.argtypes = [wt.HANDLE, ctypes.c_size_t,
                                                 ctypes.c_size_t]
        k32.SetProcessWorkingSetSize.restype = wt.BOOL
        _WIN_TRIM = (k32.GetCurrentProcess, psapi.EmptyWorkingSet,
                     k32.SetProcessWorkingSetSize, ctypes)
    return _WIN_TRIM


def _release_working_set_windows() -> bool:
    """Hand this process's working set back to Windows. True when it took."""
    try:
        get_proc, empty_ws, set_ws_size, ctypes = _win_trim_fns()
        handle = get_proc()
        ok = bool(empty_ws(handle))
        if not ok:
            # Documented fallback: (size_t)-1 for both bounds asks Windows to
            # trim to the minimum, which is what EmptyWorkingSet wraps.
            ok = bool(set_ws_size(handle, ctypes.c_size_t(-1),
                                  ctypes.c_size_t(-1)))
        if not ok:
            logger.debug("Working-set trim refused by Windows (err %s)",
                         ctypes.get_last_error())
        return ok
    except Exception:
        logger.debug("Working-set trim unavailable", exc_info=True)
        return False


def prune_scaled_registry() -> int:
    """Drop registry entries whose widget is gone. Returns how many went.

    _SCALED_WIDGETS_REGISTRY gains an entry for every widget ever built with
    a scaled() dimension, keyed by id(). The weakrefs inside go dead when the
    widget does, but the ENTRIES were only ever reaped inside
    _recalculate_all_scaled_dimensions — i.e. on a DPI or ui-scale change,
    which most sessions never see. Every page rebuild therefore left its
    widgets' rows behind for the life of the process.

    Reaping them also keeps the registry HONEST: the key is id(widget), and
    CPython reuses ids, so a dead row can be adopted by an unrelated widget
    allocated at the same address and hand it another widget's baseline.
    """
    dead_ids: list[int] = []
    for widget_id, dimensions in list(_SCALED_WIDGETS_REGISTRY.items()):
        for dim_type, entry in list(dimensions.items()):
            if len(entry) < 3 or entry[2]() is None:
                dimensions.pop(dim_type, None)
        if not dimensions:
            dead_ids.append(widget_id)
    for widget_id in dead_ids:
        _SCALED_WIDGETS_REGISTRY.pop(widget_id, None)
    return len(dead_ids)


def light_memory_sweep() -> int:
    """Give back what costs nothing to give back. Returns entries reclaimed.

    The count is the point of the return: a sweep that found nothing is a
    sweep that should not be repeated on the same cadence, and the caller
    uses it to back off.

    Everything here is either dead already (registry rows whose widget is
    gone) or rebuilt for free by the next event (watcher indices, once
    nothing is being watched). Nothing decoded is thrown away and no page is
    handed back, so running this on a short cadence costs the user nothing —
    which is what lets a weak machine reclaim MORE often rather than less.

    Deliberately excludes three things that the full trim does:

    - the cover / view / pixmap caches, because dropping them means
      re-decoding every image the next time the page is looked at;
    - ``gc.collect(2)``, a full-heap walk;
    - the monitor's snapshot verdicts. That one is not merely expensive to
      rebuild, it is expensive ON THE GUI THREAD: every process has to go
      through the full pipeline again, measured at 13x a normal poll. The
      idle trimmer called it once a minute, forever.
    """
    reclaimed = 0
    try:
        reclaimed += prune_scaled_registry()
    except Exception:
        pass
    try:
        from core.watcher import prune_watcher_caches
        reclaimed += prune_watcher_caches() or 0
    except Exception:
        pass
    return reclaimed


def trim_process_memory(full: bool = True) -> None:
    """Sweep memory: purge image/cover cache, run GC and hand the working
    set back to the OS.

    If full is False (Stage 1/2), clears light view cache and dead registry
    while preserving cover pixmaps for 0 ms resume — but STILL hands the
    working set back to the OS: that call (EmptyWorkingSet on Windows,
    malloc_trim(0) on Linux) is a near-free syscall on its own, confirmed
    by direct timing (0.01ms), and it's what actually produces the visible
    RAM drop on minimize. It's deliberately NOT bundled with gc.collect()
    or the other cache purges below, which stay full=True only — those are
    the genuinely expensive part (gc.collect() walking the whole object
    graph), not this.
    If full is True (game launch/exit, Stage 3 deep idle, manual trim), ALSO
    purges covers, watcher/monitor caches, and runs full GC generations 2, 1, 0.
    """
    _rss_before = None   # [DIAG]
    try:
        import psutil
        _rss_before = psutil.Process().memory_info().rss   # [DIAG]
    except Exception:
        pass
    try:
        clear_view_cache()
    except Exception:
        pass
    try:
        prune_scaled_registry()
    except Exception:
        pass
    if full:
        try:
            from ui.widgets.game_items import trim_cover_cache
            trim_cover_cache()
        except Exception:
            pass
        try:
            from core.monitor import get_monitor
            get_monitor().prune_caches()
        except Exception:
            pass
        try:
            from core.watcher import prune_watcher_caches
            prune_watcher_caches()
        except Exception:
            pass
        try:
            from PySide6.QtGui import QPixmapCache
            QPixmapCache.clear()
        except Exception:
            pass
        try:
            # Every logged traceback (this codebase uses exc_info=True
            # freely) makes linecache hold the full source of each frame's
            # file for the life of the process. Cheap to drop, rebuilt on
            # demand next time something raises.
            import linecache
            linecache.clearcache()
        except Exception:
            pass
        try:
            import gc
            gc.collect(2)
            gc.collect(1)
            gc.collect(0)
        except Exception:
            pass
    # Working-set release runs regardless of full — confirmed cheap on its
    # own (see docstring), and it's specifically what makes a light trim
    # visible in Task Manager rather than just clearing a couple of caches.
    if platform.system() == "Windows":
        _release_working_set_windows()
    elif platform.system() == "Linux":
        try:
            import ctypes
            # glibc malloc_trim(0) returns unused heap memory back to the OS on Linux
            ctypes.CDLL("libc.so.6").malloc_trim(0)
        except Exception:
            pass
    try:
        app = QApplication.instance()
        if app:
            from PySide6.QtCore import QEvent
            app.sendPostedEvents(None, QEvent.Type.DeferredDelete.value if hasattr(QEvent.Type, "DeferredDelete") else 52)
            app.processEvents()
    except Exception:
        pass
    if _rss_before is not None:   # [DIAG]
        try:
            import psutil
            _rss_after = psutil.Process().memory_info().rss
            _before_mb = _rss_before / (1024 * 1024)
            _after_mb = _rss_after / (1024 * 1024)
            _delta_mb = _after_mb - _before_mb
            logger.info(f"[DIAG] trim_process_memory(full={full}): "
                        f"rss {_before_mb:.1f}MB -> {_after_mb:.1f}MB "
                        f"({'+' if _delta_mb >= 0 else ''}{_delta_mb:.1f}MB)")
        except Exception:
            pass


def _pixmap_bytes(px: QPixmap) -> int:
    return max(1, px.width() * px.height() * (px.depth() // 8 or 4))


# Thumbnails are kept separately and by count: they are a few kilobytes each,
# so the strip of them costs less than one of the pictures above.
_THUMB_CACHE: "OrderedDict[tuple, QPixmap]" = OrderedDict()
_THUMB_CACHE_MAX = 128


def _screen_pixel_bounds() -> tuple:
    """The largest screen's size in real pixels — no image needs more."""
    app = QApplication.instance()
    if app is None:
        return 3840, 2160
    w = h = 0
    for s in app.screens():
        g, r = s.geometry(), s.devicePixelRatio() or 1.0
        w = max(w, int(g.width() * r))
        h = max(h, int(g.height() * r))
    return max(1280, w), max(720, h)


def viewer_pixmap(path: str) -> QPixmap:
    """A decoded image ready to show, cached, and never bigger than a screen.

    Two costs are cut, and only one of them is the cache. A picture larger
    than the display cannot show more than the display holds, so it is
    brought down to that ONCE, on the way in — which is also what keeps the
    cache affordable: a 6000×4544 photograph is 109 MB held whole and 33 MB
    held at screen size, and the viewer cannot tell the difference.

    Keyed on the file's timestamp and length as well as its path, so a
    picture that was replaced on disk is decoded afresh.
    """
    try:
        st = os.stat(path)
        key = (path, st.st_mtime_ns, st.st_size)
    except OSError:
        key = None
    if key is not None:
        hit = _VIEW_CACHE.get(key)
        if hit is not None:
            _VIEW_CACHE.move_to_end(key)
            return hit

    px = load_pixmap_any(path)
    if px.isNull():
        return px
    max_w, max_h = _screen_pixel_bounds()
    if px.width() > max_w or px.height() > max_h:
        px = px.scaled(max_w, max_h, Qt.AspectRatioMode.KeepAspectRatio,
                       Qt.TransformationMode.SmoothTransformation)
    if key is not None:
        _VIEW_CACHE[key] = px
        total = sum(_pixmap_bytes(p) for p in _VIEW_CACHE.values())
        while len(_VIEW_CACHE) > 1 and total > _VIEW_CACHE_BYTES:
            _k, dropped = _VIEW_CACHE.popitem(last=False)
            total -= _pixmap_bytes(dropped)
    return px


def thumbnail_pixmap(path: str, w: int, h: int) -> QPixmap:
    """A small, cached copy of *path*, at the screen's real pixel count.

    Kept apart from viewer_pixmap because the sizes are not comparable: a
    strip of these costs less than one full picture, so they can all be held
    while the big ones cannot. The decode is asked to produce a reduced image
    where the format allows — JPEG halves natively, PNG cannot, so this is a
    saving on some files and merely harmless on the rest.
    """
    try:
        st = os.stat(path)
        key = (path, st.st_mtime_ns, st.st_size, w, h)
    except OSError:
        key = None
    if key is not None:
        hit = _THUMB_CACHE.get(key)
        if hit is not None:
            _THUMB_CACHE.move_to_end(key)
            return hit

    dpr = display_scale()
    need_w, need_h = max(1, int(w * dpr)) * 2, max(1, int(h * dpr)) * 2
    px = QPixmap()
    try:
        from PySide6.QtCore import QSize
        from PySide6.QtGui import QImageReader
        reader = QImageReader(path)
        reader.setAutoTransform(True)
        src = reader.size()
        if src.isValid() and src.width() > 0:
            sw, sh, shift = src.width(), src.height(), 0
            while shift < 3 and sw // 2 >= need_w and sh // 2 >= need_h:
                sw //= 2
                sh //= 2
                shift += 1
            if shift:
                reader.setScaledSize(QSize(sw, sh))
            img = reader.read()
            if not img.isNull():
                px = QPixmap.fromImage(img)
    except Exception as e:
        logger.debug(f"Reduced decode failed for '{path}': {e}")
    if px.isNull():
        px = load_pixmap_any(path)
    if px.isNull():
        return px

    out = scaled_for_screen(px, w, h)
    if key is not None:
        _THUMB_CACHE[key] = out
        while len(_THUMB_CACHE) > _THUMB_CACHE_MAX:
            _THUMB_CACHE.popitem(last=False)
    return out


def display_scale() -> float:
    """How many real pixels the screen puts in one of Qt's.

    1.0 on an ordinary display, 1.5 at Windows' 150%, 2.0 on a Mac retina.

    The LARGEST screen factor is taken, not the current one: a window can be
    dragged to another monitor, and an image with more detail than the screen
    it lands on merely shrinks, while one with less is visibly rough.
    """
    app = QApplication.instance()
    if app is None:
        return 1.0
    try:
        return max([s.devicePixelRatio() for s in app.screens()] or [1.0])
    except Exception:
        return 1.0


# Design baseline: logical work-area width (Qt DIPs) that matches the
# validated manual-100% look — typical 4K panel at OS 150% (≈2560 DIP).
# Ideal auto = availableGeometry / (2560 x 1440), the smaller of the two ratios
# (see auto_scale_for_area).
# DIPs already include OS scale on Windows, macOS and Linux (Qt high-DPI),
# so changing Scale/DPR keeps the same physical chrome size without a
# second ÷ OS% (that double-count is what pushed 4K@150% to ~133–200%).
# Callers MUST grow window geometry with ui_scale (fonts alone = compressed).
# Downscale floor is dynamic; below it, scrolls finish the fit.
_UI_RES_REF_WIDTH = 2560
# The height that goes with it (16:9). Growing from the width alone made every
# ultrawide panel look like a bigger screen than it is: 3440x1440 at OS 100%
# is an ordinary-density monitor, not 134% of the baseline. A work area is only
# "larger than the OS scale accounts for" when it is larger both ways.
_UI_RES_REF_HEIGHT = 1440
# Share of a screen's height a work area keeps once the taskbar is taken off.
_UI_WORK_AREA_FRACTION = 0.97
_UI_SCALE_IDEAL_MIN = 0.50
_UI_SCALE_IDEAL_MAX = 4.00   # e.g. 8K @ OS 100% ≈ 300%+
_UI_SCALE_QUALITY_MAX = 4.00
_UI_SCALE_ABS_FLOOR = 0.50


# Global registry for widgets with scaled dimensions that need recalculation on DPI change
_SCALED_WIDGETS_REGISTRY: dict[int, dict] = {}  # widget_id -> {'width': (original, method), 'height': (original, method), 'size': ((w_orig, h_orig), method)}
# Re-entrancy guard: while a recalc is running, its own setFixedSize calls must
# NOT re-register — registering would re-baseline the freshly written
# "original" values from already-scaled pixels.
_SCALED_RECALC_IN_PROGRESS: bool = False

# Registrations since the registry was last swept. It gains a row per widget
# ever given a scaled() dimension and only ever lost them on a DPI change or
# a dialog closing — so a session that rebuilds a long list a few times an
# hour, and closes no dialogs, grew it all day. Sweeping HERE bounds it
# wherever widgets are built, instead of wherever someone remembered to ask.
_SCALED_SINCE_SWEEP: int = 0
# Far enough apart that the sweep is lost in the noise of building the
# widgets that triggered it, close enough that the registry never holds
# more than a page or two of dead rows.
_SCALED_SWEEP_EVERY: int = 2000


def _register_scaled_dimension(widget: QWidget, dimension_type: str, original_value: float | tuple, current_value: int | tuple) -> None:
    """Register a widget dimension that uses scaled() for recalculation on DPI change.
    
    Args:
        widget: The widget with the scaled dimension
        dimension_type: 'width', 'height', or 'size' (for setFixedSize)
        original_value: The original unscaled value (float or tuple for size)
        current_value: The current scaled value (int or tuple for size)
    """
    try:
        widget_id = id(widget)
        if widget_id not in _SCALED_WIDGETS_REGISTRY:
            _SCALED_WIDGETS_REGISTRY[widget_id] = {}
        import weakref
        _SCALED_WIDGETS_REGISTRY[widget_id][dimension_type] = (original_value, current_value, weakref.ref(widget))
        global _SCALED_SINCE_SWEEP
        _SCALED_SINCE_SWEEP += 1
        if _SCALED_SINCE_SWEEP >= _SCALED_SWEEP_EVERY:
            _SCALED_SINCE_SWEEP = 0
            prune_scaled_registry()
    except Exception:
        pass

def _recalculate_all_scaled_dimensions(only_within: "QWidget | None" = None) -> None:
    """Re-apply every registered scaled dimension at the CURRENT ui_scale.

    *only_within*: restrict the pass to this widget and its descendants. A
    window that follows the player between monitors (the overlay) re-scales on
    its own; walking and re-laying-out every registered widget of the app —
    every library card — for that would be a visible hitch in the game it is
    drawn over, and would act on windows whose scale is not its business.

    Each registry entry keeps the weakref captured at registration — that is
    the exact connection to the live widget: it resolves for any widget that
    still exists (top-level, page child, hidden popup — its place in the tree
    is irrelevant) and fails exactly when the widget is really gone, so dead
    entries are pruned without a fragile id()-based re-walk of the widget tree
    (a recycled Python id could re-apply an OLD widget's dims to an unrelated
    new one).

    setFixedSize calls made BY the recalc are not re-registered (guard flag);
    otherwise every re-apply would re-baseline the "original" values from
    pixels that are already scaled.
    """
    global _SCALED_RECALC_IN_PROGRESS
    if _SCALED_RECALC_IN_PROGRESS:
        return
    _SCALED_RECALC_IN_PROGRESS = True
    try:
        recalc_count = 0
        dead: list[tuple[int, str]] = []
        for widget_id, dimensions in list(_SCALED_WIDGETS_REGISTRY.items()):
            for dim_type, entry in list(dimensions.items()):
                # Tolerate legacy 2-tuple entries (no weakref) — prune them.
                if len(entry) < 3:
                    dead.append((widget_id, dim_type))
                    continue
                original_value, _current, widget_ref = entry
                widget = widget_ref()
                if widget is None:
                    dead.append((widget_id, dim_type))
                    continue
                if only_within is not None and widget is not only_within:
                    try:
                        if not only_within.isAncestorOf(widget):
                            continue
                    except RuntimeError:
                        continue
                try:
                    if dim_type in ('size', 'min_size', 'max_size'):
                        # setFixedSize / setMinimumSize / setMaximumSize -
                        # original is tuple (w_orig, h_orig)
                        w_orig, h_orig = original_value
                        new_w = int(scaled(w_orig, widget))
                        new_h = int(scaled(h_orig, widget))
                        _apply_dim_setter(widget, dim_type, (new_w, new_h))
                        dimensions[dim_type] = (original_value, (new_w, new_h), widget_ref)
                        recalc_count += 1
                    elif dim_type in ('width', 'height',
                                      'min_width', 'min_height',
                                      'max_width', 'max_height'):
                        # Single-axis setters - original is float
                        new_v = int(scaled(original_value, widget))
                        _apply_dim_setter(widget, dim_type, new_v)
                        dimensions[dim_type] = (original_value, new_v, widget_ref)
                        recalc_count += 1
                    widget.updateGeometry()
                    # A hidden (stacked) page keeps its stale geometry until
                    # its layout is invalidated; force it so the next show
                    # (or event loop) re-lays-out at the new scale.
                    try:
                        parent = widget.parentWidget()
                        if parent is not None:
                            pl = parent.layout()
                            if pl is not None:
                                pl.invalidate()
                    except Exception:
                        pass
                except Exception as e:
                    logger.warning(f"Failed to recalculate {dim_type} for {type(widget).__name__}: {e}")
        for widget_id, dim_type in dead:
            dims = _SCALED_WIDGETS_REGISTRY.get(widget_id)
            if dims is None:
                continue
            dims.pop(dim_type, None)
            if not dims:
                _SCALED_WIDGETS_REGISTRY.pop(widget_id, None)
        logger.info(f"Recalculated {recalc_count} dimensions for {len(_SCALED_WIDGETS_REGISTRY)} widgets")
    except Exception as e:
        logger.warning(f"Failed to recalculate scaled dimensions: {e}")
    finally:
        _SCALED_RECALC_IN_PROGRESS = False


def _apply_dim_setter(widget: QWidget, dim_type: str, value) -> None:
    """Route a recalculated dimension to the QWidget setter it came from."""
    if dim_type == 'size':
        widget.setFixedSize(*value)
    elif dim_type == 'min_size':
        widget.setMinimumSize(*value)
    elif dim_type == 'max_size':
        widget.setMaximumSize(*value)
    elif dim_type == 'width':
        widget.setFixedWidth(value)
    elif dim_type == 'height':
        widget.setFixedHeight(value)
    elif dim_type == 'min_width':
        widget.setMinimumWidth(value)
    elif dim_type == 'min_height':
        widget.setMinimumHeight(value)
    elif dim_type == 'max_width':
        widget.setMaximumWidth(value)
    elif dim_type == 'max_height':
        widget.setMaximumHeight(value)


def _dim_actual_expected(widget, dim_type, design):
    """``(actual, expected)`` for one tracked dimension at the CURRENT scale.

    ``expected`` is ``round(design * ui_scale)`` (min_px floors are not
    remembered, so tiny widgets may report an intentional floor as a diff —
    fine for a diagnostic dump).
    """
    scale = ui_scale(widget)
    exp = lambda v: int(round(v * scale))
    if dim_type == 'min_size':
        return tuple(widget.minimumSize()), (exp(design[0]), exp(design[1]))
    if dim_type == 'max_size':
        return tuple(widget.maximumSize()), (exp(design[0]), exp(design[1]))
    if dim_type == 'size':
        return (widget.width(), widget.height()), (exp(design[0]), exp(design[1]))
    getter = {
        'width': lambda: widget.width(),
        'height': lambda: widget.height(),
        'min_width': lambda: widget.minimumWidth(),
        'min_height': lambda: widget.minimumHeight(),
        'max_width': lambda: widget.maximumWidth(),
        'max_height': lambda: widget.maximumHeight(),
    }[dim_type]
    return getter(), exp(design)


def _trace_scaled_state(tag: str) -> None:
    """SAVESYNC_TRACE=1: dump the exact chrome state for a before/after diff.

    Logs the effective ui_scale, every visible top-level window's geometry,
    and each registered scaled dimension whose ACTUAL value differs from what
    the current scale demands — the stale winners behind a "partly bigger"
    restore. No-op without the env var; never raises.
    """
    if os.environ.get("SAVESYNC_TRACE") != "1":
        return
    try:
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance()
        if app is None:
            return
        lines = [f"ui_scale={ui_scale():.3f}"]
        for w in app.topLevelWidgets():
            try:
                if not w.isWindow() or not w.isVisible():
                    continue
                g = w.geometry()
                lines.append(
                    f"  window {type(w).__name__}: {g.width()}x{g.height()} "
                    f"@ {g.x()},{g.y()} min {w.minimumWidth()}x{w.minimumHeight()}")
            except Exception:
                continue
        for widget_id, dims in list(_SCALED_WIDGETS_REGISTRY.items()):
            for dim_type, entry in list(dims.items()):
                if len(entry) < 3:
                    continue
                original_value, _current, widget_ref = entry
                widget = widget_ref()
                if widget is None:
                    continue
                # Hidden pages (stacked tabs) keep stale geometries by design;
                # they re-lay-out when shown. Only visible widgets matter.
                if not widget.isVisible():
                    continue
                try:
                    actual, expected = _dim_actual_expected(
                        widget, dim_type, original_value)
                    if actual != expected:
                        on = widget.objectName() or "-"
                        lines.append(
                            f"  MISMATCH {type(widget).__name__}[{on}].{dim_type}: "
                            f"design={original_value} actual={actual} expected={expected}")
                except Exception:
                    continue
        if len(lines) > 1:
            logger.info("[TRACE] scaled state (%s):\n%s", tag, "\n".join(lines))
    except Exception:
        pass


# Monkey-patch QWidget methods to track scaled dimensions — fixed AND
# min/max. Only dimensions passed through ``scaled()`` (a ScaledValue) are
# registered; plain raw pixel values stay fixed. Without the min/max legs a
# scale change grew the floors and forgot to shrink them back (a widget that
# had ``setMinimumWidth(scaled(120, self))`` at 1.5 kept 180 px at 1.0).
_original_setFixedSize = QWidget.setFixedSize
_original_setFixedWidth = QWidget.setFixedWidth
_original_setFixedHeight = QWidget.setFixedHeight
_original_setMinimumSize = QWidget.setMinimumSize
_original_setMinimumWidth = QWidget.setMinimumWidth
_original_setMinimumHeight = QWidget.setMinimumHeight
_original_setMaximumSize = QWidget.setMaximumSize
_original_setMaximumWidth = QWidget.setMaximumWidth
_original_setMaximumHeight = QWidget.setMaximumHeight


def _make_tracked_setter(original, dim_type):
    """Build a tracked setter for one QWidget size method.

    Pair setters (``size``/``min_size``/``max_size``) register per-axis, so a
    fully or partially scaled pair survives a scale change; single-axis
    setters register their own dim type. While ``_SCALED_RECALC_IN_PROGRESS``
    is set the recalc's own calls are not re-registered (no re-baselining).
    """
    def _tracked(self, *args):
        original(self, *args)
        if _SCALED_RECALC_IN_PROGRESS:
            return
        try:
            if dim_type in ('size', 'min_size', 'max_size'):
                w, h = args
                if isinstance(w, ScaledValue) and isinstance(h, ScaledValue):
                    _register_scaled_dimension(
                        self, dim_type, (w.design, h.design), (int(w), int(h)))
                elif isinstance(w, ScaledValue):
                    axis = 'width' if dim_type == 'size' else dim_type.replace('size', 'width')
                    _register_scaled_dimension(self, axis, w.design, int(w))
                elif isinstance(h, ScaledValue):
                    axis = 'height' if dim_type == 'size' else dim_type.replace('size', 'height')
                    _register_scaled_dimension(self, axis, h.design, int(h))
            elif isinstance(args[0], ScaledValue):
                _register_scaled_dimension(self, dim_type, args[0].design, int(args[0]))
        except Exception:
            pass
    _tracked.__name__ = f"_tracked_{original.__name__}"
    return _tracked


QWidget.setFixedSize = _make_tracked_setter(_original_setFixedSize, 'size')
QWidget.setFixedWidth = _make_tracked_setter(_original_setFixedWidth, 'width')
QWidget.setFixedHeight = _make_tracked_setter(_original_setFixedHeight, 'height')
QWidget.setMinimumSize = _make_tracked_setter(_original_setMinimumSize, 'min_size')
QWidget.setMinimumWidth = _make_tracked_setter(_original_setMinimumWidth, 'min_width')
QWidget.setMinimumHeight = _make_tracked_setter(_original_setMinimumHeight, 'min_height')
QWidget.setMaximumSize = _make_tracked_setter(_original_setMaximumSize, 'max_size')
QWidget.setMaximumWidth = _make_tracked_setter(_original_setMaximumWidth, 'max_width')
QWidget.setMaximumHeight = _make_tracked_setter(_original_setMaximumHeight, 'max_height')


def _scale_screen_of(widget: QWidget | None):
    """The screen *widget*'s scale is measured on, or None for "the primary".

    Normally the screen the widget is on. A window that is shown wherever the
    player's attention is rather than where it last was — the overlay — can
    define ``scale_screen()`` to answer for the screen it is ABOUT to appear
    on: while hidden, a window is still bound to the last monitor it was on,
    and everything it measures before it is shown (text sizes baked into
    labels, fixed widths) would come out for that one. Looked up on the
    widget's top-level window, so every child of such a window agrees.
    """
    if widget is None:
        return None
    try:
        top = widget.window()
        pick = getattr(top, "scale_screen", None)
        if callable(pick):
            screen = pick()
            if screen is not None:
                return screen
    except Exception:
        logger.debug("scale_screen() failed", exc_info=True)
    return widget.screen()


def _work_area_dip(widget: QWidget | None = None) -> tuple:
    """Work-area (width, height) in Qt device-independent pixels (logical).

    Already accounts for OS Scale / Retina on Windows, macOS and Linux.
    """
    screen = _scale_screen_of(widget)
    if screen is None:
        screen = QApplication.primaryScreen()
    if screen is None:
        return _UI_RES_REF_WIDTH, 1400
    try:
        ag = screen.availableGeometry()
        return max(1, int(ag.width())), max(1, int(ag.height()))
    except Exception:
        return _UI_RES_REF_WIDTH, 1400


def _work_area_width_dip(widget: QWidget | None = None) -> int:
    return _work_area_dip(widget)[0]


# The smallest work area the full layout is comfortable in, in logical px —
# below it the automatic scale shrinks the UI just enough to fit.
_UI_FIT_W = 1100.0
_UI_FIT_H = 700.0


def auto_scale_for_area(width_dip: float, height_dip: float) -> float:
    """The automatic UI scale for a work area of *width_dip* x *height_dip*
    Qt DIPs.

    The goal is the SAME text and button size on every screen. The OS display
    scale has already sized a DIP for each screen's density, so the answer is
    100% almost everywhere (a 2560x1600 laptop at OS 150% and a 4K monitor at
    OS 150% both come out at exactly 100%). It only departs from that when the
    OS scale and the screen disagree:

    - a work area too small for the layout (a 1280x720 logical desktop):
      shrinks only as far as needed to fit, by whichever of width/height runs
      out first;
    - a work area far larger than the OS scale accounts for (4K at OS 100% =
      3840x2160 DIP): grows proportionally to the 2560x1440 baseline (-> 150%)
      so controls keep the same physical size — never beyond what fits. It
      has to be larger in BOTH directions: an ultrawide 3440x1440 is wide but
      not dense, and stays at 100%.
    """
    w, h = float(width_dip), float(height_dip)
    fit = min(w * 0.96 / _UI_FIT_W, h * 0.96 / _UI_FIT_H)
    if w >= float(_UI_RES_REF_WIDTH):
        grow = min(w / float(_UI_RES_REF_WIDTH),
                   h / (float(_UI_RES_REF_HEIGHT) * _UI_WORK_AREA_FRACTION))
        return max(1.0, min(grow, fit))
    return max(0.50, min(1.0, fit))


def resolution_scale(widget: QWidget | None = None) -> float:
    """Chrome scale from the **logical** work area (see auto_scale_for_area)."""
    return auto_scale_for_area(*_work_area_dip(widget))

def ui_scale_ideal(widget: QWidget | None = None) -> float:
    """Auto target: see auto_scale_for_area (100% unless the screen forces otherwise)."""
    ideal = resolution_scale(widget)
    return max(_UI_SCALE_IDEAL_MIN, min(_UI_SCALE_IDEAL_MAX, ideal))


def ui_scale_quality_min(widget: QWidget | None = None) -> float:
    """Dynamic downscale floor before fonts smudge — by logical width.

    Smaller work areas may go toward ~55%; at/above the 2560 baseline hold
    ~70%. Below the floor, keep it and use scrollbars instead of crushing glyphs.
    """
    w = float(_work_area_width_dip(widget))
    if w >= 1280.0:
        return 0.70    # the automatic scale is never below 100% from here up
    if w <= 640.0:
        return _UI_SCALE_ABS_FLOOR
    t = (w - 640.0) / (1280.0 - 640.0)
    return _UI_SCALE_ABS_FLOOR + t * 0.05


def _read_ui_scale_auto() -> bool:
    if _ui_scale_auto_preview is not None:
        return bool(_ui_scale_auto_preview)
    try:
        from core.config_manager import get_config
        return bool(get_config().get("ui_scale_auto", True))
    except Exception:
        return True


def _read_ui_scale_pref() -> float:
    if _ui_scale_preview is not None:
        return float(_ui_scale_preview)
    try:
        from core.config_manager import get_config
        return float(get_config().get("ui_scale_factor", 1.0) or 1.0)
    except Exception:
        return 1.0


def ui_scale(widget: QWidget | None = None) -> float:
    """Logical UI scale for chrome (buttons, paddings, QSS fonts).

    **Auto**: see auto_scale_for_area, then readability clamp. DIPs already
    embed Windows/macOS/Linux scaling, so switching OS % keeps physical size.
    Examples: 4K@150%→100%, 4K@100%→150%, 2560x1600@150%→100%,
    FHD@100%→100%, 8K@100%→300%.
    Manual: ``ui_scale_factor`` 50–150%.

    Scaling fonts without resizing the window compresses the layout — callers
    must grow/shrink window geometry with the same factor.
    """
    if _read_ui_scale_auto():
        return max(
            ui_scale_quality_min(widget),
            min(_UI_SCALE_QUALITY_MAX, ui_scale_ideal(widget)),
        )
    return max(0.50, min(4.00, _read_ui_scale_pref()))


def scale_window_geometry(window: QWidget, prev: float, cur: float) -> None:
    """Grow/shrink *window* with a ui_scale change (not maximised).

    Upscaling chrome inside a fixed frame is what makes the UI look crushed;
    the window footprint has to move with the scale.
    Also triggers refresh_styles on child widgets to update their internal scaling.
    
    Saves pre-scale geometry for dirty state restoration if auto DPI is active.
    """
    if window is None or prev is None or cur is None:
        return
    if prev <= 0 or abs(cur - prev) < 0.02:
        return
    try:
        if hasattr(window, "isMaximized") and window.isMaximized():
            return
    except Exception:
        pass
    
    # Save pre-scale geometry for dirty state restoration (auto DPI only)
    try:
        from core.config_manager import get_config
        config = get_config()
        if config.get("ui_scale_auto", True):
            # Only save if this is an auto-triggered scale change
            if hasattr(window, "_pre_scale_geometry"):
                window._pre_scale_geometry = window.geometry()
            else:
                window._pre_scale_geometry = window.geometry()
    except Exception:
        pass
    
    ratio = cur / prev
    try:
        geo = window.geometry()
        nw = int(round(geo.width() * ratio))
        nh = int(round(geo.height() * ratio))
        screen = window.screen() if hasattr(window, "screen") else None
        if screen is None:
            screen = QApplication.primaryScreen()
        if screen is not None:
            ag = screen.availableGeometry()
            nw = min(max(640, nw), max(640, int(ag.width() * 0.96)))
            nh = min(max(480, nh), max(480, int(ag.height() * 0.96)))
        else:
            nw, nh = max(640, nw), max(480, nh)
        window.resize(nw, nh)
        # Refresh child widgets to apply new scale to internal dimensions
        _refresh_child_widgets(window)
    except Exception:
        pass


def _refresh_child_widgets(widget: QWidget) -> None:
    """Recursively refresh styles on all child widgets after scale change.
    
    Also updates fixed sizes, layouts, and internal widget dimensions to
    maintain proper proportions across gadgets, sidebar, and content areas.
    """
    try:
        # First refresh the widget itself if it has refresh_styles
        if hasattr(widget, 'refresh_styles'):
            try:
                widget.refresh_styles()
            except Exception:
                pass
        
        # Trigger layout recalculation to redistribute space proportionally
        if hasattr(widget, 'layout'):
            try:
                widget.layout().activate()
                widget.layout().update()
            except Exception:
                pass
        
        # Force widget geometry update
        try:
            widget.updateGeometry()
        except Exception:
            pass
        
        # Force widget repaint to ensure new dimensions are applied
        try:
            widget.update()
        except Exception:
            pass
        
        # Then recursively process children
        for child in widget.findChildren(QWidget):
            if child is widget:
                continue
            try:
                if hasattr(child, 'refresh_styles'):
                    child.refresh_styles()
                
                # Update fixed widths/heights that use scaled()
                if hasattr(child, 'minimumWidth') and child.minimumWidth() > 0:
                    child.updateGeometry()
                if hasattr(child, 'minimumHeight') and child.minimumHeight() > 0:
                    child.updateGeometry()
                
                # Force update of explicitly fixed sizes (widgets that use setFixedWidth/Height)
                # This ensures widgets with fixed dimensions get recalculated based on new scale
                if hasattr(child, 'width') and child.width() > 0:
                    child.updateGeometry()
                if hasattr(child, 'height') and child.height() > 0:
                    child.updateGeometry()
                
                # Update fixed sizes to maintain proportions
                if hasattr(child, 'sizePolicy'):
                    try:
                        child.updateGeometry()
                    except Exception:
                        pass
                
                # Force layout update for child
                if hasattr(child, 'layout') and child.layout():
                    try:
                        child.layout().activate()
                        child.layout().update()
                    except Exception:
                        pass
                
                # Force widget geometry update
                try:
                    child.updateGeometry()
                except Exception:
                    pass
                
                # Force widget repaint
                try:
                    child.update()
                except Exception:
                    pass
                        
            except Exception:
                continue
    except Exception:
        pass


def scale_all_top_level_windows(prev: float, cur: float) -> None:
    """Apply :func:`scale_window_geometry` to every visible top-level window.
    
    Also re-centers dialogs after scaling to maintain proper positioning.
    """
    app = QApplication.instance()
    if app is None or prev is None or cur is None:
        return
    if prev <= 0 or abs(cur - prev) < 0.02:
        return
    try:
        widgets = list(app.topLevelWidgets())
    except Exception:
        return
    for w in widgets:
        try:
            if not w.isWindow() or not w.isVisible():
                continue
            fit = getattr(w, "fit_geometry_to_scale", None)
            if callable(fit):
                # A window that keeps track of the scale its size belongs to
                # (the main window) is resized from THAT, not from the caller's
                # *prev* — which is wrong for it after any change it sat out.
                fit(cur)
            else:
                scale_window_geometry(w, prev, cur)
            if hasattr(w, "_last_ui_scale"):
                w._last_ui_scale = cur
            # Re-center dialogs after scaling
            if hasattr(w, "_center_on_parent"):
                try:
                    w._center_on_parent()
                except Exception:
                    pass
        except Exception:
            continue


_ui_scale_preview: float | None = None
_ui_scale_auto_preview: bool | None = None


def restore_pre_scale_geometry(window: QWidget) -> None:
    """Restore window geometry to pre-scale state if auto DPI was active.
    
    Called when user cancels DPI auto-scale changes to revert to previous size.
    """
    if window is None:
        return
    try:
        if hasattr(window, "_pre_scale_geometry"):
            geo = window._pre_scale_geometry
            if geo.isValid():
                window.setGeometry(geo)
                delattr(window, "_pre_scale_geometry")
    except Exception:
        pass


def set_ui_scale_preview(factor: float | None) -> None:
    """Temporary manual multiplier for live Settings preview; ``None`` = config."""
    global _ui_scale_preview
    if factor is None:
        _ui_scale_preview = None
        return
    _ui_scale_preview = max(0.50, min(4.00, float(factor)))


def set_ui_scale_auto_preview(auto: bool | None) -> None:
    """Temporary auto/manual flag for live Settings preview; ``None`` = config."""
    global _ui_scale_auto_preview
    _ui_scale_auto_preview = None if auto is None else bool(auto)


def clear_ui_scale_preview() -> None:
    """Drop both scale preview overrides (after Save / Cancel / reload)."""
    set_ui_scale_preview(None)
    set_ui_scale_auto_preview(None)


def scaled(px: int, widget: QWidget | None = None, *, min_px: int = 1) -> "ScaledValue":
    """Design pixels × ``ui_scale``, floored at *min_px*.

    Returns a ``ScaledValue`` — an int that remembers the design value it was
    computed from — so the fixed-size monkey-patches can tell "this dimension
    is DPI-intended" from a plain raw pixel value. Plain pixels are left
    alone (Qt DIPs already embed the OS scale); only explicitly scaled
    dimensions re-apply on ui_scale changes. Arithmetic on the result drops
    the marker: computed sizes (popup heights, offsets) are deliberately
    never registered."""
    v = max(min_px, int(round(px * ui_scale(widget))))
    return ScaledValue(px, v)


class ScaledValue(int):
    """int subclass carrying the design value it was scaled from.

    See :func:`scaled`. Plain Python class (CPython forbids nonempty
    ``__slots__`` on int subclasses) — the ``design`` attribute lives on a
    regular instance dict, so arithmetic and equality behave exactly like int
    while the marker survives."""

    def __new__(cls, design: float, value: int):
        self = int.__new__(cls, value)
        self.design = design
        return self


_FONT_SIZE_PX_RE = None
_CSS_PX_RE = None


def scale_stylesheet_fonts(qss: str, factor: float | None = None) -> str:
    """Rewrite CSS ``Npx`` lengths by *factor* (default ``ui_scale``).

    Design-time QSS stays at 100% integers. At apply time we scale fonts
    **and** padding/margins/radii/mins so inverse Windows compensation does
    not leave chrome padding at full OS size while text shrinks (blurry or
    mismatched proportions). ``0px`` stays 0; other lengths floor at 1px so
    hairline borders remain visible.
    """
    if not qss:
        return qss
    if factor is None:
        factor = ui_scale()
    if abs(factor - 1.0) < 1e-6:
        return qss
    global _CSS_PX_RE
    if _CSS_PX_RE is None:
        import re
        # Match length tokens like 13px / 10px — not inside identifiers.
        _CSS_PX_RE = re.compile(r"(?<![A-Za-z0-9_])(\d+)px\b")

    def _repl(m):
        n0 = int(m.group(1))
        if n0 == 0:
            return "0px"
        return f"{max(1, int(round(n0 * factor)))}px"

    return _CSS_PX_RE.sub(_repl, qss)


def lock_min_size(widget: QWidget, w: int | None = None, h: int | None = None,
                  *, policy_h=None, policy_v=None) -> None:
    """Keep a control from being crushed below its chrome footprint."""
    if w is not None:
        # Keep a ScaledValue (if given) so the tracked setters register the
        # design value; plain ints stay untracked exactly as before.
        widget.setMinimumWidth(max(1, w))
    if h is not None:
        widget.setMinimumHeight(max(1, h))
    if policy_h is not None or policy_v is not None:
        from PySide6.QtWidgets import QSizePolicy
        cur = widget.sizePolicy()
        widget.setSizePolicy(
            policy_h if policy_h is not None else cur.horizontalPolicy(),
            policy_v if policy_v is not None else cur.verticalPolicy(),
        )


def dialog_host_geometry(dialog: QWidget):
    """Parent frame if usable, else the dialog's / primary screen work area."""
    parent = dialog.parentWidget()
    if parent is not None and parent.isVisible():
        geo = parent.frameGeometry()
        if geo.width() >= 200 and geo.height() >= 200:
            return geo
    screen = dialog.screen() or QApplication.primaryScreen()
    if screen is not None:
        return screen.availableGeometry()
    return None


class DialogSizeResult(NamedTuple):
    """Resize-first dialog sizing result.

    *width* / *height* are the applied size (screen-capped). *prefer_w* /
    *prefer_h* are the uncapped content footprint. *capped_** mean resize
    alone could not fit — enable scroll via ``mediate_panel_scroll``.
    """
    width: int
    height: int
    capped_w: bool
    capped_h: bool
    prefer_w: int
    prefer_h: int


def preferred_dialog_size(
    dialog: QWidget,
    *,
    min_w: int = 480,
    min_h: int = 400,
    prefer_w: int | None = None,
    prefer_h: int | None = None,
    max_width_frac: float = 0.92,
    max_height_frac: float = 0.92,
) -> tuple[int, int, bool, bool, int, int]:
    """Content footprint capped to the host/screen.

    Returns ``(w, h, capped_w, capped_h, prefer_w, prefer_h)`` — the last two
    are the uncapped targets (resize-first intent).
    """
    target_w = max(1, prefer_w if prefer_w is not None else min_w)
    target_h = max(1, prefer_h if prefer_h is not None else min_h)
    ref = dialog_host_geometry(dialog)
    if ref is None:
        return target_w, target_h, False, False, target_w, target_h
    max_w = max(1, int(ref.width() * max_width_frac))
    max_h = max(1, int(ref.height() * max_height_frac))
    w, h = min(target_w, max_w), min(target_h, max_h)
    return w, h, target_w > max_w, target_h > max_h, target_w, target_h


def apply_adaptive_dialog_size(
    dialog: QWidget,
    *,
    min_w: int = 480,
    min_h: int = 400,
    prefer_w: int | None = None,
    prefer_h: int | None = None,
    max_width_frac: float = 0.92,
    max_height_frac: float = 0.92,
) -> DialogSizeResult:
    """Resize-first panel sizing for every dialog.

    Rule (all panels):
      1. Resize to the content footprint when it fits the work area.
      2. If it does not fit (low resolution / small host), clamp to the work
         area and let ``mediate_panel_scroll`` enable H and/or V scrollbars.
      3. The user may still enlarge freely afterward.
    """
    _MAX = 16777215
    ref = dialog_host_geometry(dialog)
    max_w = int(ref.width() * max_width_frac) if ref is not None else (
        prefer_w if prefer_w is not None else min_w)
    max_h = int(ref.height() * max_height_frac) if ref is not None else (
        prefer_h if prefer_h is not None else min_h)
    floor_w = min(min_w, max_w) if ref is not None else min_w
    floor_h = min(min_h, max_h) if ref is not None else min_h
    dialog.setMinimumWidth(max(1, floor_w))
    dialog.setMinimumHeight(max(1, floor_h))
    dialog.setMaximumWidth(_MAX)
    dialog.setMaximumHeight(_MAX)
    w, h, capped_w, capped_h, tw, th = preferred_dialog_size(
        dialog,
        min_w=min_w,
        min_h=min_h,
        prefer_w=prefer_w,
        prefer_h=prefer_h,
        max_width_frac=max_width_frac,
        max_height_frac=max_height_frac,
    )
    dialog.resize(w, h)
    return DialogSizeResult(w, h, capped_w, capped_h, tw, th)


def mediate_panel_scroll(
    scroll: QScrollArea,
    size: DialogSizeResult | None = None,
    *,
    capped_w: bool = False,
    capped_h: bool = False,
    list_content: bool = False,
) -> None:
    """Enable H/V scrollbars only when resize could not fit the panel.

    *list_content*: scroll hosts a growing list inside an already-fitted
    panel — keep vertical ``AsNeeded`` so long lists remain reachable even
    when the dialog itself was not height-capped. Horizontal still follows
    the resize-first rule (bars only when width was capped), unless the
    list is known to need them after a width cap.
    """
    from PySide6.QtWidgets import QScrollArea
    if not isinstance(scroll, QScrollArea):
        return
    if size is not None:
        capped_w = size.capped_w
        capped_h = size.capped_h
    # Horizontal: only when the panel could not grow wide enough.
    scroll.setHorizontalScrollBarPolicy(
        Qt.ScrollBarPolicy.ScrollBarAsNeeded if capped_w
        else Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    if list_content:
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    else:
        scroll.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded if capped_h
            else Qt.ScrollBarPolicy.ScrollBarAlwaysOff)


def page_scroll_caps(scroll: QScrollArea) -> tuple[bool, bool]:
    """Whether page content *must* scroll (viewport cannot hold the minimum).

    Uses ``minimumSizeHint`` / ``minimumWidth|Height``, not preferred
    ``sizeHint`` — preferred sizes are often larger than a normal window and
    would force H/V bars even when layout downscaling can still fit. Scroll
    engages on low resolutions (e.g. 720p) only when the floor still overflows.
    """
    from PySide6.QtWidgets import QScrollArea
    if not isinstance(scroll, QScrollArea):
        return False, False
    vp = scroll.viewport()
    content = scroll.widget()
    if vp is None or content is None:
        return False, False
    avail_w, avail_h = vp.width(), vp.height()
    if avail_w < 40 or avail_h < 40:
        return False, False
    mins = content.minimumSizeHint()
    need_w = max(mins.width(), content.minimumWidth())
    need_h = max(mins.height(), content.minimumHeight())
    # Ignore bogus zero/empty hints (some hosts report 0 until first layout).
    if need_w < 8:
        need_w = 0
    if need_h < 8:
        need_h = 0
    return (
        need_w > 0 and need_w > avail_w + 2,
        need_h > 0 and need_h > avail_h + 2,
    )


def mediate_page_scroll(
    scroll: QScrollArea,
    *,
    list_content: bool = False,
) -> None:
    """Resize-first scroll policy for main-window pages (not dialogs).

    Prefer fitting via layout / UI scale / window size. Enable H and/or V
    only when the content *minimum* still overflows the viewport (typical on
    720p or a heavily shrunk window). Growing lists use ``list_content`` so
    vertical stays ``AsNeeded`` after the panel itself fitted.
    """
    capped_w, capped_h = page_scroll_caps(scroll)
    mediate_panel_scroll(
        scroll, capped_w=capped_w, capped_h=capped_h,
        list_content=list_content)


class PageScrollMixin:
    """Register page ``QScrollArea``s and re-mediate on resize/show.

    Use on Overview / Library / Sync / Backups / Settings / Cheats. Does not
    resize the main window — only toggles scrollbars when the stack viewport
    cannot hold the content footprint.
    """

    def _register_page_scroll(self, scroll, *, list_content: bool = False):
        scrolls = getattr(self, "_page_scrolls", None)
        if scrolls is None:
            self._page_scrolls = []
            scrolls = self._page_scrolls
        scrolls.append((scroll, list_content))
        mediate_page_scroll(scroll, list_content=list_content)

    def _remediate_page_scrolls(self):
        for scroll, list_content in list(getattr(self, "_page_scrolls", [])):
            try:
                if scroll is not None:
                    mediate_page_scroll(scroll, list_content=list_content)
            except RuntimeError:
                pass

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # Viewport sizes settle after this layout pass.
        QTimer.singleShot(0, self._remediate_page_scrolls)

    def showEvent(self, event):
        super().showEvent(event)
        QTimer.singleShot(0, self._remediate_page_scrolls)


def fit_dialog_to_content(
    dialog: QWidget,
    content: QWidget,
    *,
    chrome_h: int = 0,
    chrome_w: int = 0,
    min_w: int = 480,
    min_h: int = 400,
) -> DialogSizeResult:
    """Resize *dialog* to *content*'s natural size plus chrome (resize-first)."""
    content.adjustSize()
    hint = content.sizeHint()
    prefer_w = max(min_w, hint.width() + max(0, chrome_w))
    prefer_h = max(min_h, hint.height() + max(0, chrome_h))
    return apply_adaptive_dialog_size(
        dialog,
        min_w=min(min_w, prefer_w),
        min_h=min(min_h, prefer_h),
        prefer_w=prefer_w,
        prefer_h=prefer_h,
    )


def measure_dialog_prefer(
    dialog: QWidget,
    *,
    min_w: int = 480,
    min_h: int = 400,
) -> tuple[int, int]:
    """Content footprint after layout activation (post-build)."""
    lay = dialog.layout()
    if lay is not None:
        try:
            lay.activate()
        except Exception:
            pass
    try:
        dialog.ensurePolished()
    except Exception:
        pass
    hint = dialog.sizeHint()
    mins = dialog.minimumSizeHint()
    prefer_w = max(min_w, hint.width(), mins.width(), dialog.minimumWidth())
    prefer_h = max(min_h, hint.height(), mins.height(), dialog.minimumHeight())
    return prefer_w, prefer_h


def finalize_adaptive_dialog_size(
    dialog: QWidget,
    *,
    min_w: int = 480,
    min_h: int = 400,
    scroll=None,
    list_content: bool = False,
    max_width_frac: float = 0.92,
    max_height_frac: float = 0.92,
) -> DialogSizeResult:
    """Post-build resize-first: grow to content, scroll only when capped.

    Call after the dialog layout is populated. Replaces the common anti-pattern
    of ``apply_adaptive_dialog_size(min_w, min_h)`` before ``_build`` (which
    treated the floor as the preferred size and left useless scrollbars).
    """
    prefer_w, prefer_h = measure_dialog_prefer(
        dialog, min_w=min_w, min_h=min_h)
    size = apply_adaptive_dialog_size(
        dialog,
        min_w=min_w,
        min_h=min_h,
        prefer_w=prefer_w,
        prefer_h=prefer_h,
        max_width_frac=max_width_frac,
        max_height_frac=max_height_frac,
    )
    # Prefer the user's last manual size when it still fits the host.
    if restore_dialog_geometry(dialog):
        if prefer_h is not None and dialog.height() < prefer_h:
            dialog.resize(dialog.width(), prefer_h)
        # Recompute caps from the restored footprint vs host.
        host = dialog_host_geometry(dialog)
        if host is not None:
            max_w = int(host.width() * max_width_frac)
            max_h = int(host.height() * max_height_frac)
            size = DialogSizeResult(
                dialog.width(), dialog.height(),
                dialog.width() >= max_w - 2, dialog.height() >= max_h - 2,
                prefer_w, prefer_h,
            )
    hook_dialog_geometry_save(dialog)
    if scroll is not None:
        mediate_panel_scroll(scroll, size, list_content=list_content)
    return size



def emoji_icon(glyph: str, px: int = 16, dpr: float = 1.0):
    """Render *glyph* into a QIcon, transparent background, centred.

    For buttons that want an emoji. Setting one as button TEXT is at the
    mercy of the widget's padding and of whether the button's font has the
    glyph — a 24px button with the theme's default padding has no room to
    draw it at all, and the result is a control that looks empty but still
    takes clicks. Painted into a pixmap it is an icon like any other, sized
    by setIconSize and unaffected by either.
    """
    from PySide6.QtGui import QIcon, QPixmap, QPainter, QFont
    dpr = max(1.0, float(dpr or 1.0))
    side = max(1, int(round(px * dpr)))
    pm = QPixmap(side, side)
    pm.setDevicePixelRatio(dpr)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    try:
        font = QFont()
        # Emoji carry their own side bearings; a full-size glyph clips.
        font.setPixelSize(max(1, int(px * 0.84)))
        painter.setFont(font)
        painter.drawText(pm.rect(), Qt.AlignmentFlag.AlignCenter, glyph)
    finally:
        painter.end()
    return QIcon(pm)


def center_dialog(dialog: QWidget) -> None:
    """Put *dialog* in the middle of the window it belongs to.

    Qt places a dialog wherever the window manager feels like unless it is
    told, which for a large panel means it can open with its title bar off
    the top of the screen or hugging a corner. Centred on the parent window
    when there is one, on the screen when there is not, and clamped to the
    work area either way so no edge of it lands outside.

    Call AFTER the size is settled; centring a dialog that then grows leaves
    it off-centre by half the growth.
    """
    from PySide6.QtGui import QGuiApplication
    try:
        parent = dialog.parentWidget()
        anchor = parent.window() if parent is not None else None
        geo = dialog.frameGeometry()
        if anchor is not None and anchor.isVisible():
            geo.moveCenter(anchor.frameGeometry().center())
            screen = anchor.screen() or QGuiApplication.primaryScreen()
        else:
            screen = dialog.screen() or QGuiApplication.primaryScreen()
            if screen is None:
                return
            geo.moveCenter(screen.availableGeometry().center())
        if screen is not None:
            avail = screen.availableGeometry()
            geo.moveLeft(max(avail.left(), min(geo.left(), avail.right() - geo.width())))
            geo.moveTop(max(avail.top(), min(geo.top(), avail.bottom() - geo.height())))
        dialog.move(geo.topLeft())
    except (RuntimeError, AttributeError):
        pass


def keep_dialog_on_screen(dialog: QWidget, anchor: QWidget | None = None,
                          follow_anchor: bool = False) -> bool:
    """Put an open *dialog* back where it can be seen once the monitors have changed. True when it was moved.

    A dialog is placed once, when it opens. A monitor switched off, unplugged or made primary afterwards moves
    the main window (Windows takes it to the screen that is left) and leaves the dialog where it was: on a
    screen no longer in front of the user, or on none at all - found hours later, still asking.

    *follow_anchor* with a visible *anchor* (the window the dialog belongs to): on another screen than the
    anchor, the dialog is centred on the anchor again, as it was opened. Otherwise it is only rescued when it
    sits on NO screen - onto the anchor's when the anchor is visible, else the primary one - and a dialog on a
    monitor that is still there is left where the user put it.
    """
    from PySide6.QtGui import QGuiApplication
    try:
        if dialog is None or not dialog.isVisible():
            return False
        geo = dialog.frameGeometry()
        here = QGuiApplication.screenAt(geo.center())
        anchor_up = anchor is not None and anchor.isVisible()
        if follow_anchor and anchor_up:
            target = anchor.screen()
            if target is None or here == target:
                return False
            geo.moveCenter(anchor.frameGeometry().center())
        else:
            if here is not None:
                return False
            target = (anchor.screen() if anchor_up else None) or QGuiApplication.primaryScreen()
            if target is None:
                return False
            geo.moveCenter(target.availableGeometry().center())
        avail = target.availableGeometry()
        geo.moveLeft(max(avail.left(), min(geo.left(), avail.right() - geo.width())))
        geo.moveTop(max(avail.top(), min(geo.top(), avail.bottom() - geo.height())))
        dialog.move(geo.topLeft())
        return True
    except (RuntimeError, AttributeError):
        return False


def hook_dialog_geometry_save(dialog: QWidget) -> None:
    """Remember size/pos when a QDialog finishes (after manual resize)."""
    if getattr(dialog, "_geom_save_hooked", False):
        return
    finished = getattr(dialog, "finished", None)
    if finished is None:
        return
    dialog._geom_save_hooked = True
    finished.connect(lambda *_a, d=dialog: save_dialog_geometry(d))


def dialog_geometry_key(dialog: QWidget) -> str:
    """Stable config key for a dialog class (override via ``_geometry_key``)."""
    custom = getattr(dialog, "_geometry_key", None)
    if isinstance(custom, str) and custom.strip():
        return custom.strip()
    return dialog.__class__.__name__


def save_dialog_geometry(dialog: QWidget, key: str | None = None) -> None:
    """Persist the dialog's current geometry for the next open."""
    try:
        from core.config_manager import get_config
        geo = dialog.normalGeometry() if hasattr(dialog, "normalGeometry") else dialog.geometry()
        k = key or dialog_geometry_key(dialog)
        store = dict(get_config().get("dialog_geometries", {}) or {})
        store[k] = {
            "x": int(geo.x()), "y": int(geo.y()),
            "w": int(geo.width()), "h": int(geo.height()),
        }
        get_config().set("dialog_geometries", store)
    except Exception:
        pass


def restore_dialog_geometry(dialog: QWidget, key: str | None = None) -> bool:
    """Apply a saved geometry if it still fits the work area. Returns True if used."""
    try:
        from core.config_manager import get_config
        k = key or dialog_geometry_key(dialog)
        store = get_config().get("dialog_geometries", {}) or {}
        geo = store.get(k)
        if not isinstance(geo, dict):
            return False
        w = max(200, int(geo.get("w", 0)))
        h = max(160, int(geo.get("h", 0)))
        x = int(geo.get("x", 0))
        y = int(geo.get("y", 0))
        host = dialog_host_geometry(dialog)
        if host is not None:
            # Reject stale sizes that no longer fit (e.g. after scale/monitor change).
            if w > host.width() * 0.98 or h > host.height() * 0.98:
                return False
            x = max(host.x(), min(x, host.x() + host.width() - w))
            y = max(host.y(), min(y, host.y() + host.height() - h))
        dialog.setGeometry(x, y, w, h)
        return True
    except Exception:
        return False


def clear_dialog_geometries() -> None:
    """Drop remembered dialog sizes (auto-scale may need a fresh fit)."""
    try:
        from core.config_manager import get_config
        get_config().set("dialog_geometries", {})
    except Exception:
        pass


def pixmap_from_bytes(data: bytes) -> QPixmap:
    """Decode raw image bytes to a QPixmap, falling back to PIL (+
    pillow_avif) for formats Qt has no plugin for.

    Forum attachment CDNs (confirmed on a real one) serve AVIF under a .png/.jpg
    URL — QPixmap.loadFromData alone just fails on it, silently, leaving a
    preview thumbnail blank while the same bytes decode fine through PIL.
    store_picture (image_cache.py) already has this fallback
    for the full download-and-cache path; the smaller preview-only thumbnail
    loaders (CandidatePreviewDialog, EnrichmentMergeDialog) didn't, which is
    why a candidate could download correctly yet never show a preview.
    Returns a null QPixmap if neither decoder can read it.
    """
    px = QPixmap()
    if px.loadFromData(data):
        return px
    try:
        from PIL import Image as _PILImage
        import io as _io
        from ui.image_cache import limit_pillow_pixels
        limit_pillow_pixels(_PILImage)
        if data[:12][4:8] == b"ftyp" and b"avif" in data[:32]:
            try:
                import pillow_avif  # noqa: F401
            except ImportError:
                pass
        pil_img = _PILImage.open(_io.BytesIO(data))
        if pil_img.mode != "RGB":
            pil_img = pil_img.convert("RGB")
        buf = _io.BytesIO()
        pil_img.save(buf, "PNG")
        px2 = QPixmap()
        px2.loadFromData(buf.getvalue())
        return px2
    except Exception:
        return QPixmap()


def scaled_for_screen(px: QPixmap, w: int, h: int,
                      mode=Qt.AspectRatioMode.KeepAspectRatio) -> QPixmap:
    """*px* fitted to a w×h area, at the screen's real pixel count.

    Qt's coordinates are not pixels on a display that magnifies: fitting an
    image to them throws away the detail the magnification then has to invent
    back, which is what makes a picture look soft in a small frame and fine
    filling the screen — the bigger the frame, the less was thrown away. The
    result is built at the real count and stamped with the scale, so it is
    drawn one pixel to one pixel while still occupying the w×h asked for.
    """
    if px.isNull():
        return px
    dpr = display_scale()
    out = px.scaled(max(1, int(round(w * dpr))), max(1, int(round(h * dpr))),
                    mode, Qt.TransformationMode.SmoothTransformation)
    out.setDevicePixelRatio(dpr)
    return out


class ForegroundWatcher(QObject):
    """Tells you the moment another window comes to the front.

    A window that has to stay above a running game cannot wait for a poll to
    come round. A game takes the foreground back on every alt-tab, every
    loading screen, every time it is clicked, and it puts itself above
    everything as it does — so a window re-asserting itself only once a
    second spends most of that second behind the game. Re-asserting at the
    instant the foreground changes is what the overlay does, and it is why
    the overlay stays up where a timer alone does not.

    Windows only: elsewhere the window manager honours "stays on top" without
    help, and start() simply does nothing. One hook is shared by everyone who
    asks for it, and it is taken down when the last of them stops.
    """

    changed = Signal(int)          # the window that came forward

    _instance = None

    @classmethod
    def instance(cls) -> "ForegroundWatcher":
        if cls._instance is None:
            cls._instance = ForegroundWatcher()
        return cls._instance

    def __init__(self):
        super().__init__()
        self._hook = None
        self._proc = None
        self._users = 0

    def start(self):
        self._users += 1
        if self._users == 1:
            self._install()

    def stop(self):
        self._users = max(0, self._users - 1)
        if self._users == 0:
            self._remove()

    def _install(self):
        if platform.system() != "Windows" or self._hook is not None:
            return
        try:
            import ctypes
            from ctypes import wintypes
            from PySide6.QtCore import QTimer

            EVENT_SYSTEM_FOREGROUND = 0x0003
            WINEVENT_OUTOFCONTEXT = 0x0000
            WINEVENTPROC = ctypes.WINFUNCTYPE(
                None, ctypes.c_void_p, wintypes.DWORD, wintypes.HWND,
                ctypes.c_long, ctypes.c_long, wintypes.DWORD, wintypes.DWORD)

            def _fired(_hook, _event, hwnd, _obj, _child, _tid, _time):
                # Back to the event loop before touching anything Qt owns:
                # this runs from inside a Windows message, not from ours.
                try:
                    QTimer.singleShot(0, lambda h=int(hwnd or 0):
                                      self.changed.emit(h))
                except Exception:
                    pass

            self._proc = WINEVENTPROC(_fired)      # a ref, or it is collected
            self._hook = ctypes.windll.user32.SetWinEventHook(
                EVENT_SYSTEM_FOREGROUND, EVENT_SYSTEM_FOREGROUND, None,
                self._proc, 0, 0, WINEVENT_OUTOFCONTEXT)
            if not self._hook:
                self._hook, self._proc = None, None
        except Exception as e:
            logger.debug(f"Could not watch the foreground window: {e}")
            self._hook, self._proc = None, None

    def _remove(self):
        if self._hook is None:
            return
        try:
            import ctypes
            ctypes.windll.user32.UnhookWinEvent(self._hook)
        except Exception as e:
            logger.debug(f"Could not stop watching the foreground: {e}")
        finally:
            self._hook, self._proc = None, None


class TopmostPinMixin:
    """Keep a dialog above a fullscreen game, without a focus war.

    A plain Qt dialog cannot surface itself over a game that keeps reclaiming
    the foreground — raise_() only re-stacks our own windows. Re-asserting
    HWND_TOPMOST on a timer does, and SWP_NOACTIVATE keeps it from stealing
    the game's focus. Unlike the overlay this deliberately does NOT set
    WS_EX_TOOLWINDOW, so the dialog stays in the taskbar and alt-tab.

    Shared by the save-confirmation panel and the sync-conflict dialog: both
    are decisions the user has to make while a game may be in front.
    """

    _TOPMOST_INTERVAL_MS = 1000

    def start_topmost_pin(self):
        """Begin re-pinning (Windows only — elsewhere the window manager
        honours WindowStaysOnTopHint on its own)."""
        import platform
        from PySide6.QtCore import QTimer
        if platform.system() != "Windows":
            return
        timer = getattr(self, "_topmost_timer", None)
        if timer is None:
            timer = QTimer(self)
            timer.setInterval(self._TOPMOST_INTERVAL_MS)
            timer.timeout.connect(self.repin_topmost)
            self._topmost_timer = timer
        if not timer.isActive():
            timer.start()
        self.repin_topmost()

    def repin_topmost(self):
        try:
            import ctypes
            hwnd = int(self.winId())
            user32 = ctypes.windll.user32
            SWP_NOSIZE, SWP_NOMOVE = 0x0001, 0x0002
            SWP_NOACTIVATE, SWP_NOOWNERZORDER = 0x0010, 0x0200
            HWND_TOPMOST = -1
            user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0,
                                SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE | SWP_NOOWNERZORDER)
        except Exception:
            pass

    def stop_topmost_pin(self):
        timer = getattr(self, "_topmost_timer", None)
        if timer is not None:
            try:
                timer.stop()
            except RuntimeError:
                pass


def swap_scroll_widget(scroll, new_widget):
    """Put *new_widget* into *scroll*, disposing of the previous one safely.

    ``takeWidget()`` hands the old widget back with NO parent, and an
    unparented widget that is still visible is a TOP-LEVEL one — Qt gives it
    a real window. For a virtual list the holder is as tall as the WHOLE
    list (570 rows is ~116 000 px), so Windows was asked for a window that
    size, clamped it to 32767, and logged the failure once per relayout:

        QWindowsWindow::setGeometry: Unable to set geometry 1020x116352
        ... Resulting geometry: 1020x32767

    That clamp is not cosmetic. The layout goes on placing rows at their
    real offsets while the window ends at 32767, so every row past the clamp
    is drawn somewhere its clicks never arrive — which is what "only the
    first title responds" was.

    Hidden while it still has a parent, and given one again immediately, it
    never becomes a window. Destruction still goes through deleteLater, so
    a row the caller is mid-way through reading stays alive to the end of
    the turn.
    """
    old = scroll.widget()
    if old is not None:
        # Before takeWidget, while it is still a child of something.
        try:
            old.hide()
        except RuntimeError:
            old = None
    taken = scroll.takeWidget()
    if taken is not None:
        # Re-parented BEFORE setWidget, not after: setWidget lays the area
        # out, and any turn spent parentless is a turn Qt may decide this
        # thing is a window.
        try:
            taken.hide()
            taken.setParent(scroll)
        except RuntimeError:
            taken = None
    scroll.setWidget(new_widget)
    if taken is not None:
        try:
            taken.deleteLater()
        except RuntimeError:
            pass
    return taken


def pin_window_topmost(widget, interval_ms: int = 1000):
    """Re-assert HWND_TOPMOST for *widget* while it exists (Windows only).

    The standalone form of TopmostPinMixin, for a dialog that is opened FROM
    a pinned one and cannot subclass it. Without this such a child loses the
    race: its parent re-pins itself every second and the child — modal,
    waiting for an answer — disappears behind it a moment after opening.

    Returns the timer so the caller can stop it; it is parented to *widget*,
    so it also dies with the dialog.
    """
    import platform
    from PySide6.QtCore import QTimer
    if platform.system() != "Windows":
        return None

    def _repin():
        try:
            import ctypes
            user32 = ctypes.windll.user32
            SWP_NOSIZE, SWP_NOMOVE = 0x0001, 0x0002
            SWP_NOACTIVATE, SWP_NOOWNERZORDER = 0x0010, 0x0200
            user32.SetWindowPos(int(widget.winId()), -1, 0, 0, 0, 0,
                                SWP_NOSIZE | SWP_NOMOVE
                                | SWP_NOACTIVATE | SWP_NOOWNERZORDER)
        except Exception:
            pass

    timer = QTimer(widget)
    timer.setInterval(int(interval_ms))
    timer.timeout.connect(_repin)
    timer.start()
    _repin()
    # Kept on the widget, so a box IT opens can take the pin over (exec_over_pinned).
    widget._topmost_pin_timer = timer
    return timer


def _running_topmost_pin(window):
    """The timer re-pinning *window* above everything, when one is running: its own (TopmostPinMixin) or one
    pin_window_topmost started for it. None otherwise. (The overlay and the pins keep timers of the same name
    with jobs of their own: they are not dialogs, and are left to them.)"""
    candidates = [getattr(window, "_topmost_pin_timer", None)]
    if hasattr(window, "start_topmost_pin"):
        candidates.append(getattr(window, "_topmost_timer", None))
    for timer in candidates:
        try:
            if timer is not None and timer.isActive():
                return timer
        except RuntimeError:
            continue
    return None


def exec_over_pinned(dlg, parent=None) -> int:
    """exec() *dlg*, kept in front of the windows above it that re-pin themselves topmost.

    The save-confirmation panel, and what it opens, re-assert HWND_TOPMOST once a second. A message box one of them
    owns - "the folder does not exist", from a row's open button - came up for a moment and then went UNDER the
    panel, and the panel waited on an answer nobody could see. Two windows both re-pinning do not settle either,
    they alternate: so while the box is up the pin is the box's, and each window that held one gets it back after.
    With no such window above *dlg* this is plain exec()."""
    from PySide6.QtCore import Qt
    held = []                                       # (window, its timer)
    seen: set = set()
    w = parent.window() if parent is not None else None
    while w is not None and id(w) not in seen:
        seen.add(id(w))
        timer = _running_topmost_pin(w)
        if timer is not None:
            held.append((w, timer))
        up = w.parentWidget()
        w = up.window() if up is not None else None
    if not held:
        return dlg.exec()
    own = None
    try:
        dlg.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        for _w, timer in held:
            timer.stop()
        own = pin_window_topmost(dlg)
    except RuntimeError:
        logger.debug("could not hand the topmost pin to the dialog", exc_info=True)
    try:
        return dlg.exec()
    finally:
        try:
            if own is not None:
                own.stop()
        except RuntimeError:
            pass
        for window, timer in held:
            try:
                if hasattr(window, "start_topmost_pin"):
                    window.start_topmost_pin()          # (re-pins at once, then on its timer)
                else:
                    timer.start()
            except RuntimeError:
                pass


def apply_game_friendly_flags(dialog):
    """Window recipe for a dialog that may open over a running game: on top
    where the platform supports it, and shown without stealing focus."""
    import platform
    from PySide6.QtCore import Qt
    flags = (Qt.WindowType.Dialog
             | Qt.WindowType.CustomizeWindowHint
             | Qt.WindowType.WindowTitleHint
             | Qt.WindowType.WindowCloseButtonHint)
    if platform.system() == "Windows":
        flags |= Qt.WindowType.WindowStaysOnTopHint
    dialog.setWindowFlags(flags)
    dialog.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)


class ElidedLabel(QLabel):
    """One-line label that shortens its text in the MIDDLE to fit, keeping the
    full value in the tooltip.

    Paths are the wrong shape for word wrap: they are one long token, so a
    wrapped label grows to three or four lines and — inside a list of a few
    hundred rows — both buries the rest of the row and makes the list
    unreadable. Eliding in the middle keeps the two ends that identify a path
    (the drive and the leaf) while the whole thing stays available on hover.
    """

    def __init__(self, text: str = "", parent=None, *, own_tooltip: bool = True):
        super().__init__(parent)
        self._full = ""
        # False when a parent row owns the tip (hover on stretch/engine still
        # shows the full title; this label alone is only as wide as its text).
        self._own_tooltip = own_tooltip
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setMinimumWidth(scaled(40, self))
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setFullText(text)

    def setFullText(self, text: str):
        self._full = text or ""
        self._apply_elide()
        self.updateGeometry()

    def fullText(self) -> str:
        return self._full

    def sizeHint(self):
        from PySide6.QtCore import QSize
        metrics = QFontMetrics(self.font())
        # Slack: elidedText() is stricter than horizontalAdvance, and QSS
        # fonts may polish after the first hint.
        return QSize(metrics.horizontalAdvance(self._full) + 8, metrics.height())

    def minimumSizeHint(self):
        from PySide6.QtCore import QSize
        metrics = QFontMetrics(self.font())
        return QSize(40, metrics.height())

    def _apply_elide(self):
        # Re-eliding is measuring text, and a resize is a STREAM of events —
        # a window drag sends one per step, and a list of a few hundred rows
        # holds a thousand of these labels. Nothing about a middle-elide
        # changes unless the WIDTH does, yet a vertical drag, or a relayout
        # that moved the row without resizing it, sends the event all the
        # same. So the measuring is skipped when the width and the text are
        # the pair already measured.
        if (getattr(self, "_elided_w", None) == self.width()
                and getattr(self, "_elided_for", None) == self._full):
            return
        self._elided_w = self.width()
        self._elided_for = self._full
        metrics = QFontMetrics(self.font())
        # Before the first layout pass width is 0. Using a fake 40px budget
        # here made short names elide (file2→file2....mzsave) while a longer
        # neighbour that later got a real geometry stayed whole — looking
        # like a character-limit bug when there was ample row space.
        if self.width() <= 0:
            super().setText(self._full)
            self._sync_tooltip(elided=False)
            return
        width = max(1, self.width() - 2)
        full_w = metrics.horizontalAdvance(self._full)
        if full_w <= width:
            super().setText(self._full)
            self._sync_tooltip(elided=False)
            return
        elided = metrics.elidedText(
            self._full, Qt.TextElideMode.ElideMiddle, width)
        # ElideMiddle can replace a couple of letters with "…" and end up
        # wider than the original ("Love" → "…ve"). Keep the full text then.
        if (elided == self._full
                or metrics.horizontalAdvance(elided) >= full_w):
            super().setText(self._full)
            self._sync_tooltip(elided=False)
            return
        super().setText(elided)
        self._sync_tooltip(elided=True)

    def _sync_tooltip(self, elided: bool):
        if not self._own_tooltip:
            self.setToolTip("")
            return
        # Full value only when shortened — otherwise the tip repeats what
        # is already on screen.
        self.setToolTip(self._full if elided else "")

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # Marked, not measured. Eliding is measuring text, and a resize is a
        # stream of events that reaches EVERY row of a list — including the
        # several hundred scrolled out of sight, whose elision nobody can
        # see. Qt only paints what is visible, so the measuring is deferred
        # to paintEvent and the off-screen rows simply never pay it.
        self._elide_dirty = True

    def paintEvent(self, event):
        if getattr(self, "_elide_dirty", False):
            self._elide_dirty = False
            self._apply_elide()
        super().paintEvent(event)


class ElidedCheckBox(QCheckBox):
    """Checkbox whose own label is a path: middle-elided to fit, full value in
    the tooltip.

    Same reasoning as ElidedLabel, applied where the path IS the label. A
    plain QCheckBox sizes itself to its entire text, so one long path widens
    the row past the viewport and pushes the buttons that follow it (open,
    delete) out behind a horizontal scrollbar. Elision here is purely visual:
    callers keep the real path themselves and must never read it back off the
    label.
    """

    def __init__(self, text: str = "", parent=None):
        super().__init__(parent)
        self._full = ""
        self._tooltip_suffix = ""
        self.setMinimumWidth(scaled(80, self))
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setFullText(text)

    def setFullText(self, text: str):
        self._full = text or ""
        self.setToolTip("\n".join(p for p in (self._full, self._tooltip_suffix) if p))
        self._apply_elide()

    def fullText(self) -> str:
        return self._full

    def setTooltipSuffix(self, suffix: str):
        """Extra explanatory line kept under the full value in the tooltip."""
        self._tooltip_suffix = suffix or ""
        self.setFullText(self._full)

    def _label_offset(self) -> int:
        """Width the indicator and its spacing take away from the text."""
        style = self.style()
        return (style.pixelMetric(QStyle.PixelMetric.PM_IndicatorWidth, None, self)
                + style.pixelMetric(QStyle.PixelMetric.PM_CheckBoxLabelSpacing, None, self)
                + 4)

    def _apply_elide(self):
        # Re-eliding is measuring text, and a resize is a STREAM of events —
        # a window drag sends one per step, and a list of a few hundred rows
        # holds a thousand of these labels. Nothing about a middle-elide
        # changes unless the WIDTH does, yet a vertical drag, or a relayout
        # that moved the row without resizing it, sends the event all the
        # same. So the measuring is skipped when the width and the text are
        # the pair already measured.
        if (getattr(self, "_elided_w", None) == self.width()
                and getattr(self, "_elided_for", None) == self._full):
            return
        self._elided_w = self.width()
        self._elided_for = self._full
        metrics = QFontMetrics(self.font())
        if self.width() <= 0:
            super().setText(self._full)
            return
        width = max(1, self.width() - self._label_offset())
        full_w = metrics.horizontalAdvance(self._full)
        if full_w <= width:
            super().setText(self._full)
            return
        elided = metrics.elidedText(
            self._full, Qt.TextElideMode.ElideMiddle, width)
        if (elided == self._full
                or metrics.horizontalAdvance(elided) >= full_w):
            super().setText(self._full)
            return
        super().setText(elided)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # Marked, not measured. Eliding is measuring text, and a resize is a
        # stream of events that reaches EVERY row of a list — including the
        # several hundred scrolled out of sight, whose elision nobody can
        # see. Qt only paints what is visible, so the measuring is deferred
        # to paintEvent and the off-screen rows simply never pay it.
        self._elide_dirty = True

    def paintEvent(self, event):
        if getattr(self, "_elide_dirty", False):
            self._elide_dirty = False
            self._apply_elide()
        super().paintEvent(event)
