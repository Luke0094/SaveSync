"""
SaveSync - Main Window
NVIDIA App-inspired sidebar with Overview, Library, Sync, Backups, Settings.
"""
import logging
import platform
import re
import sys
import threading
import time
from pathlib import Path
from typing import Optional, Callable

logger = logging.getLogger(__name__)

from PySide6.QtCore import Qt, QTimer, Slot, Signal, QEvent
from PySide6.QtGui import QIcon, QAction, QPainter, QColor, QBrush
from PySide6.QtWidgets import (
    QMainWindow, QWidget, QHBoxLayout, QVBoxLayout,
    QLabel, QPushButton, QFrame, QStackedWidget,
    QSystemTrayIcon, QMenu, QApplication, QStatusBar, QMessageBox,
)

from i18n import t, get_engine
from ui.styles.theme import palette
from ui.modal_helpers import (information_window_modal, question_window_modal,
                              question_with_checkbox_window_modal, warning_window_modal)
from ui.overlay import OverlayWidget
from ui.main_window_cloud import CloudFlowsMixin
from ui.blur_modal import BlurModalWidget
from ui.pages.overview_page import OverviewPage
from ui.pages.library_page import LibraryPage
from ui.pages.sync_page import SyncPage
from ui.pages.backups_page import BackupsPage
from ui.pages.settings_page import SettingsPage
from ui.dialogs.add_game_dialog import AddGameDialog
from ui.dialogs.auto_scan_dialog import show_auto_scan_dialog
from core.config_manager import get_config
from core.library import get_library, GameEntry
from core.monitor import get_monitor
from core.backup import get_backup_manager
from core.machine import get_machine_id
from hotkeys import get_hotkey_manager
from sync import get_orchestrator
from ui.exe_icon import show_exe_icon
from ui.helpers import scaled


class NavButton(QPushButton):
    """Sidebar entry. Optional trailing status dot for put-away background work:
    blinking while running, solid green when done, solid red on failure."""

    def __init__(self, text: str, icon: str = "", parent=None):
        super().__init__(parent)
        self._icon  = icon
        self._label = text
        self._status = ""          # "" | "running" | "done" | "failed"
        self._done = 0
        self._total = 0
        self._blink_on = True
        self._update_text()
        self.setObjectName("nav_btn")
        self.setCheckable(False)
        self.setFixedHeight(scaled(44, self))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._blink = QTimer(self)
        self._blink.setInterval(520)
        self._blink.timeout.connect(self._on_blink)

    def _update_text(self):
        self.setText(f"  {self._icon}  {self._label}" if self._icon else f"  {self._label}")

    def set_active(self, active: bool):
        self.setProperty("active", "true" if active else "false")
        self.style().unpolish(self)
        self.style().polish(self)

    def update_label(self, text: str):
        self._label = text
        self._update_text()

    def set_progress(self, done: int, total: int):
        """How far the put-away work has got, as a bar along the bottom.

        A blinking dot says something is happening and nothing else; work
        the user deliberately put in the sidebar is work they cannot see, so
        "how much is left" is the one thing the sidebar has to answer. Zero
        or an unknown total clears it — an indeterminate bar would say less
        than no bar at all.
        """
        try:
            total = max(0, int(total))
            done = max(0, min(int(done), total))
        except (TypeError, ValueError):
            total = done = 0
        if (done, total) == (self._done, self._total):
            return
        self._done, self._total = done, total
        self.update()

    def set_status(self, status: str):
        """Show a trailing status indicator (running / done / failed / clear)."""
        status = (status or "").strip()
        if status not in ("", "running", "done", "failed"):
            status = ""
        self._status = status
        self.setProperty("notice", "true" if status else "false")
        self.style().unpolish(self)
        self.style().polish(self)
        if status == "running":
            self._blink_on = True
            if not self._blink.isActive():
                self._blink.start()
        else:
            self._blink.stop()
            self._blink_on = True
        self.update()

    def _on_blink(self):
        self._blink_on = not self._blink_on
        self.update()

    def paintEvent(self, event):
        super().paintEvent(event)
        if self._total > 0:
            bar = QPainter(self)
            bar.setPen(Qt.PenStyle.NoPen)
            h = 3
            y = self.height() - h
            track = QColor(palette("bg_elevated"))
            bar.setBrush(QBrush(track))
            bar.drawRect(0, y, self.width(), h)
            fill = QColor(palette("accent"))
            bar.setBrush(QBrush(fill))
            bar.drawRect(0, y, int(self.width() * self._done / self._total), h)
            bar.end()
        if not self._status:
            return
        if self._status == "running" and not self._blink_on:
            return
        if self._status == "running":
            color = QColor(palette("accent"))
        elif self._status == "done":
            color = QColor(palette("success"))
        else:
            color = QColor(palette("error"))
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(color))
        d = 8
        x = self.width() - 16
        y = (self.height() - d) // 2
        painter.drawEllipse(x, y, d, d)
        painter.end()


class ShelfCancelButton(QPushButton):
    """"Stop this" for work put away in the sidebar.

    Its own button under the notice, not a mark ON it: the notice is what
    you press to bring the work back, and putting a second meaning inside
    the same rectangle makes both of them a gamble. Smaller than the notice
    and outlined in the colour of an action you cannot undo.

    It appears only once the work has run long enough to be worth calling
    off — the same thirty seconds the please-wait sheet waits before
    offering the same thing, for the same reason: a button that flickers
    past on work that was always going to be quick is noise.
    """

    OFFER_AFTER_MS = 30_000

    def __init__(self, parent=None):
        super().__init__(t("common.cancel"), parent)
        self.setObjectName("shelf_cancel_btn")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet(
            "QPushButton#shelf_cancel_btn {"
            " background: transparent; border: 1px solid %s;"
            " border-radius: 4px; color: %s; margin: 2px 12px 6px 12px;"
            " font-size: %dpx; }"
            "QPushButton#shelf_cancel_btn:hover { background: %s22; }"
            % (palette("error"), palette("error"), scaled(11, self),
               palette("error")))
        # setFixedHeight(scaled(24)) came BEFORE this stylesheet and did not
        # know about it. In Qt's box model a QSS `margin` is taken out of the
        # widget's OWN height, so 2px top + 6px bottom + two 1px borders left
        # `scaled(24) - 10` for the label — and at the scales this app
        # actually runs at that is less than one line of an 11px font. The
        # button drew its outline, took its clicks, and had nowhere to put
        # the word: exactly "il reticolo c'è ma la scritta manca".
        #
        # minimumSizeHint() is the answer to "how tall does this have to be",
        # and for a styled widget Qt computes it from this stylesheet —
        # margin, border and font included — so it stays right on any screen
        # and at any ui_scale. A MINIMUM, not a fixed size: the design 24 is
        # honoured whenever it is big enough, and the text wins when it is not.
        self.ensurePolished()
        self.setMinimumHeight(max(int(scaled(24, self)),
                                  self.minimumSizeHint().height()))
        self.hide()
        self._armed = False
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(self.OFFER_AFTER_MS)
        self._timer.timeout.connect(self._offer)

    def watch(self, running: bool):
        """Follow the work: start the clock, or take the offer back."""
        if running:
            if not self._armed:
                self._armed = True
                self._timer.start()
            return
        self._armed = False
        self._timer.stop()
        self.hide()

    def _offer(self):
        if self._armed:
            self.show()


class MainWindow(CloudFlowsMixin, QMainWindow):
    # Emitted from the integrity-sweep worker thread; the slot that shows the
    # notice must run on the GUI thread, which a signal guarantees.
    backup_verify_problems = Signal(int, int)   # bad, total
    # Same reason: the regression check runs on a worker thread.
    save_regression_found = Signal(str, str, bool)  # game_id, newest_backup_id, after_restore
    # In-app self-check (config history restore, …) failed on a worker thread.
    self_check_failed = Signal(str, str)  # check_id, detail
    # Same thread: progress + completion of the automatic self-check sweep,
    # surfaced in the sidebar like Backup/Sync Tutti instead of blocking.
    self_check_progress = Signal(str, int, int)  # check_id, index, total
    self_check_done = Signal()
    _data_guard_done = Signal(list)     # the unpacked program files a look found gone
    # Launcher URL → exe fuzzy search finished off the GUI thread.
    launcher_exe_resolved = Signal(str, str, str)  # game_id, url, exe_path ("" if none)
    # GitHub Releases check finished off the GUI thread.
    update_available = Signal(object)  # ReleaseInfo
    # The look at the configuration on the provider found it is not the one this PC last read (core.config_sync):
    # raised from a worker thread, answered on the GUI thread. (Preflight, "push" | "sync", game id)
    config_conflict = Signal(object, str, str)
    # A scheduled archive re-backup wrote something. Same reason as the two
    # above: the archive scheduler works on its own thread and the
    # notification has to be raised on the GUI one.
    archive_backup_done = Signal(str, str)  # archive game_id, name

    def __init__(self):
        super().__init__()
        self.setWindowTitle(t("app.name"))
        # Soft floor — keep room for scroll mediation on low res (720p).
        # A high % min forced near-fullscreen and fought quality-limited scale.
        from PySide6.QtWidgets import QApplication as _QApp
        _scr = _QApp.primaryScreen()
        if _scr is not None:
            _ag = _scr.availableGeometry()
            self.setMinimumSize(
                min(720, max(640, int(_ag.width() * 0.50))),
                min(520, max(480, int(_ag.height() * 0.55))),
            )
        else:
            self.setMinimumSize(640, 480)
        # Explicitly set window icon for proper taskbar display in frozen builds.
        # Prefer .ico for Windows taskbar, fall back to .png.
        _icon = QApplication.instance().windowIcon()
        if _icon.isNull():
            _icon_candidates = [
                Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parent.parent)) / "assets" / "icon.ico",
                Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parent.parent)) / "assets" / "icon.png",
            ]
            for _ic_path in _icon_candidates:
                if _ic_path.exists():
                    _icon = QIcon(str(_ic_path))
                    break
        if not _icon.isNull():
            self.setWindowIcon(_icon)
        # Default footprint tracks ui_scale so auto compensation (e.g. 4K @
        # Win 100% ≈ 200%) still fits without page scroll on a normal open.
        from ui.helpers import ui_scale as _ui_scale
        _s = _ui_scale(self)
        _dw, _dh = int(round(1360 * _s)), int(round(880 * _s))
        if _scr is not None:
            _ag = _scr.availableGeometry()
            _dw = min(_dw, max(640, int(_ag.width() * 0.92)))
            _dh = min(_dh, max(480, int(_ag.height() * 0.92)))
        self.resize(max(640, _dw), max(480, _dh))
        self._restore_window_state()
        # The scale this window's current SIZE belongs to — not the scale now
        # in force (_last_ui_scale), which moves while the window is hidden and
        # the size does not. See fit_geometry_to_scale.
        self._geometry_scale = _ui_scale(self)
        self._active_nav_idx   = 0
        self._nav_buttons: list[NavButton] = []
        self._overlay: Optional[OverlayWidget] = None
        self._blur_modal: Optional[BlurModalWidget] = None
        self._is_modal_mode = False  # Track if window is in modal mode
        self.setProperty("xs_keep", True)  # its band-16 window is managed by ui.exclusive_app, not swept
        self._yielded_game = 0       # a game in exclusive fullscreen the app made room for (see _note_exclusive_yield)
        self._hidden_for_game = False  # True while minimised to tray for a running game
        # True once the user has manually brought the window back (tray,
        # hotkey, overlay) while _hidden_for_game was still set — i.e. mid
        # session, not the automatic restore-on-exit. Consumed by the next
        # hide/minimize to run one targeted full trim, since Stage 1/2 both
        # skip entirely while a game is running and this episode's own
        # allocations (rebuilt pages, decoded covers) would otherwise sit
        # until the game eventually exits.
        self._reopened_mid_game = False
        # Idle ticks since the last deep sweep, for the recurring upkeep
        # tick (_on_auto_memory_trim_tick). It re-deeps every
        # deep_sweep_after_sweeps() idle ticks while the person stays away
        # — a machine left for hours keeps creeping past the first sweep —
        # and every attended tick re-arms it to that threshold so the
        # first tick after they leave sweeps at once. Seeded armed for the
        # case of walking away before any attended tick has run.
        from core.concurrency import deep_sweep_after_sweeps as _dsas
        self._sweeps_since_deep = _dsas()
        # When the working set was last handed back to the OS. While the app
        # is simply in use (no pressure, nobody away) a light sweep alone
        # never calls EmptyWorkingSet / malloc_trim, so RSS just climbs.
        # WALL CLOCK, not a tick count: the sweep interval backs off while
        # ticks find nothing to prune, and "nothing to prune" says nothing
        # about RSS drift — a tick counter would stretch this to over an
        # hour. Any deep pass also refreshes it (it hands the set back too).
        import time as _time_mod
        self._last_working_set_mono = _time_mod.monotonic()
        # Store original window flags to restore properly
        self._original_window_flags = None
        # exe_path → display_name for unknown games seen this session
        self._pending_unknown: dict[str, str] = {}
        import threading as _th
        # Guards _pending_auto_scans: written by live-tracking scan threads
        # and the watchdog bridge, read on the GUI thread.
        self._bg_scan_lock = _th.Lock()
        self._pending_auto_scans: dict[str, list] = {}
        self._live_tracking_timers: dict[str, "QTimer"] = {}
        # Thread-safe deques for background restore/backup results
        from collections import deque
        self._quick_restore_results: deque = deque()  # (success, game_name) from overlay
        self._restore_results: deque = deque()         # ("step1"|"step2", ...) from full restore
        self._backup_results: deque = deque()
        # Games held back this backup run (single or Backup Tutti) by
        # create_backup's regression/unbacked gate: game_id -> (game_name,
        # flag) where flag is a BackupEntry (regression) or "unbacked".
        # Drained into a RegressionReviewDialog once the run has no more
        # backups in flight — see _finish_backup_job.
        self._backup_regression_review: dict[str, tuple[str, object]] = {}
        self._restore_lock = _th.Lock()
        self._backup_lock = _th.Lock()
        # Adaptive backup queue (Backup Tutti + single backups share the cap).
        self._backup_job_queue: deque = deque()   # dicts: game_id, force, silent
        self._backup_inflight: set[str] = set()
        # Ids whose backup is to be followed by a sync of that same one,
        # whatever "sync after backup" is set to. Kept beside the queue
        # rather than inside the result tuple, which has grown twice and
        # broken a handler each time.
        self._sync_after_backup_ids: set[str] = set()
        self._backup_queued: set[str] = set()
        # games whose exit backup arrived while another backup of them ran
        self._exit_backup_rerun: set[str] = set()
        self._backup_batch: dict | None = None    # active Tutti tally + persist
        self._backup_max_inflight: int = 2
        self._manual_path_dlg = None
        # game_id → has_cloud bool, written by the background thread in
        # _check_cloud_on_launch and consumed by _on_cloud_check_result on
        # the GUI thread — keeps the network round-trip off the GUI thread.
        self._cloud_check_lock = _th.Lock()
        self._cloud_check_results: dict[str, bool] = {}
        # game_id -> callback, set by _check_cloud_on_launch(on_resolved=...)
        # and invoked by _on_cloud_check_result() once the (backgrounded)
        # network check completes. A plain Python callable can't be passed
        # through QMetaObject.invokeMethod's Q_ARG (Qt's meta-object system
        # only marshals Qt/QVariant-compatible types), so it's stored here
        # instead and looked up by the game_id that DOES cross that boundary.
        self._cloud_check_on_resolved: dict[str, Callable] = {}
        # game_ids whose next cloud-check prompt must be skipped once: set
        # when the user has ALREADY answered the cloud question through
        # another flow (e.g. "download & add to library" on an unknown
        # game) — re-prompting "cloud saves available, download?" moments
        # later for the same decision would be a duplicate.
        self._suppress_cloud_prompt_once: set[str] = set()
        # game_id -> "no_local" | "different_machine": a cloud notification
        # SHOWN but not yet resolved by an explicit user action (the action
        # handlers pop it). Closing the prompt does NOT pop it — that is what
        # lets _toggle_overlay() re-summon it via the hotkey until decided.
        self._pending_cloud_notification: dict[str, str] = {}
        # game_id -> {"folder", "name", "provider"} of the pending "another
        # machine renamed this game" notification (see CloudFlowsMixin)
        self._pending_remote_rename: dict[str, dict] = {}
        # library game_id → orphan backup game_id (hand-added archive to adopt
        # when the user accepts the same cloud-saves notification).
        self._pending_orphan_adopt: dict[str, str] = {}
        # Unanswered "is this process really that game?" prompts:
        # (process_name, game_id) → game name. Same role as the dict above —
        # it keeps the question re-summonable by the hotkey until answered.
        self._pending_unverified: dict[tuple, str] = {}
        # Unanswered "this game moved/reinstalled — how should the new path
        # be tracked?" prompts: (game_id, new_exe_path) → (game name,
        # alternates). Unlike _pending_unverified above, tracking already
        # proceeded on the stem match — this is only kept so the hotkey can
        # re-summon the question, "it's actually …" corrections included.
        self._pending_path_changed: dict[tuple, tuple] = {}
        # Overwrite chose a new exe path whose rebase target already has its
        # own save content (a genuine second save history, not an empty
        # reinstall) — (game_id, new_exe_path) → old_exe, kept until the
        # overlay's "rebase onto it anyway, or leave both where they are"
        # question is answered. See _apply_path_overwrite.
        self._pending_overwrite_conflict: dict[tuple, str] = {}
        # A carried-save-data copy (see _carry_rebased_save_data) found its
        # target already has its own content — (game_id, new_exe_path) →
        # {old_path: new_path}, kept until the SAME overlay question
        # (show_overwrite_saves_conflict) is answered. Told apart from
        # _pending_overwrite_conflict above by which dict actually holds
        # the key; see _resolve_overwrite_saves_conflict.
        self._pending_carry_conflict: dict[tuple, dict] = {}
        # game_id → QTimer for periodic in-game backup
        self._ingame_backup_timers: dict[str, "QTimer"] = {}
        # Pending "both" conflict resolution: chain upload after download
        self._pending_both_upload: Optional[GameEntry] = None
        # game_id → the conflict's local/remote timestamps, kept from
        # detection until the user opens the comparison window from the
        # conflict notification (empty for a conflict surfaced at launch out
        # of a status recorded in an earlier session).
        self._pending_conflict_info: dict[str, dict] = {}
        # Games where the user answered "keep local" to the cross-machine
        # divergence dialog: for the rest of the session their auto syncs
        # silently go up-only instead of re-asking on every sync.
        self._cross_machine_local_only: set[str] = set()
        # Track overlay/dialog shown state per exe (session-only)
        self._session_shown_exes: set[str] = set()
        self._overlay_shown_exes: set[str] = set()
        # Open auto-scan dialog (single-game): live-detected paths are pushed
        # into it as they arrive (see _push_paths_to_open_scan_dialog).
        self._live_scan_dlg = None
        # Dialog currently backed by the blur vignette (in-game overlay
        # flows outside full modal mode) — see _show_blur_for_dialog.
        self._blur_dialog = None
        self._really_quit = False   # set by _quit_app: closeEvent must not divert to tray
        self._pending_cloud_found: list[tuple] = []  # (name, exe_path, cloud_meta|None) awaiting UI callback
        self._pending_cloud_verify: dict = {}        # exe_path -> {"name", "folders"} for the verify dialog
        import threading as _threading
        self._cloud_found_lock = _threading.Lock()
        self._exit_dialog_shown_exes: set[str] = set()
        self._tray_click_timer = QTimer()
        self._tray_click_timer.setSingleShot(True)
        self._tray_click_timer.timeout.connect(self._on_tray_single_click)

        self._apply_window_chrome()

        self._setup_ui()
        self._setup_tray()
        # After the tray, because whether there IS one decides what
        # closing the window means — and this is the way out when
        # there is not. Installed on every platform: a standard
        # shortcut costs nothing where a tray menu already offers it.
        self._install_quit_shortcut()
        self._setup_blur_modal()
        self._setup_overlay()
        self._setup_monitors()
        self._setup_hotkeys()
        self._connect_orchestrator()
        self._connect_i18n()
        self._setup_cleanup()
        self.backup_verify_problems.connect(self._on_backup_verify_problems)
        self.save_regression_found.connect(self._on_save_regression)
        self.archive_backup_done.connect(self._on_archive_backup_done)
        # Starting the app counts as using it — see _is_unattended.
        import time as _time_mod
        self._last_active_mono = _time_mod.monotonic()
        # Index zip-existence sweep. It runs as one of the scheduled/manual
        # checks now, never on its own at startup, so there is no longer a
        # result that can land before this connect.
        _bm = get_backup_manager()
        _bm.index_validation_failed.connect(self._on_index_validation_failed)
        _bm.index_validation_recovered.connect(self._on_index_validation_recovered)
        # A bound slot, not a lambda: restores run on worker threads, and only
        # a slot on a QObject is queued back onto the GUI thread — which is
        # where the in-game backup timer may be touched.
        _bm.backup_restored.connect(self._on_backup_restored_reset_timer)
        # Queued whichever thread restores: emitted INSIDE the restore, and
        # the box must not open while a frozen game is still suspended.
        _bm.restore_blocked.connect(self._on_restore_blocked,
                                    Qt.ConnectionType.QueuedConnection)
        self.launcher_exe_resolved.connect(self._on_launcher_exe_resolved)
        # backup_id SaveSync itself last restored, per game — landing on that
        # state is the intended outcome, not something to warn about.
        self._last_restored: dict[str, str] = {}
        # Games already warned about in the current episode. The post-restore
        # check samples several times, and a regression that persists would
        # otherwise raise the same prompt at every sample.
        self._regression_warned: set = set()
        # Shown but not yet answered, per game: game_id -> (backup_id,
        # after_restore). A warning the player never saw — the overlay was
        # missed, or something else took the screen — must not be lost, so the
        # hotkey re-summons it for as long as it sits here. Only an actual
        # restore or "back it up now" (see _settle_held_back) takes it out.
        self._pending_regression: dict[str, tuple[str, bool]] = {}
        # In-flight regression check + rearm (same pattern as watcher.py):
        # a second call for the same game does not start a parallel scan, but
        # is replayed when the current one finishes — so a genuine new session
        # still gets its _regression_warned / _pending_regression reset.
        self._regression_check_lock = threading.Lock()
        self._regression_checking: set[str] = set()
        self._regression_rearm: dict[str, bool] = {}
        self._setup_backup_verify()
        self._setup_auto_export_config()
        self._setup_data_guard()
        self._setup_update_check()
        self._setup_startup_self_checks()
        self._setup_p2p_friends()
        # A previous run may have died between suspending a game for a forced
        # restore and resuming it. The game would still be frozen, with
        # nothing on screen to explain why.
        try:
            from core.backup import resume_orphaned_process
            if resume_orphaned_process():
                self._status_bar.showMessage(t("backup.resumed_frozen_game"), 8000)
        except Exception as e:
            logger.debug(f"Orphaned-process resume check failed: {e}")
        
        # Store original window flags after all setup is complete
        self._original_window_flags = self.windowFlags()

    @Slot(str)
    def handleSavesyncUrl(self, url_str: str):
        from urllib.parse import unquote
        from core.resolvers import parse_launcher_url, launch_with_url
        url_str = unquote(url_str)
        parsed = parse_launcher_url(url_str)
        if parsed:
            appid = parsed.get("appid")
            if appid:
                logger.info(f"Handling launcher URL: {parsed.get('launcher')} appid={appid}")
                launch_with_url(url_str)

    def _apply_window_chrome(self):
        """Apply theme palette and dark/light title bar before mapping to eliminate white flash."""
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAutoFillBackground(True)
        try:
            from ui.styles.theme import palette, get_theme_manager
            from PySide6.QtGui import QColor, QPalette
            is_dark = get_theme_manager().is_dark()
            bg = QColor(palette("bg"))
            fg = QColor(palette("text"))
            card = QColor(palette("bg_card"))
            pal = self.palette()
            pal.setColor(QPalette.ColorRole.Window, bg)
            pal.setColor(QPalette.ColorRole.Base, bg)
            pal.setColor(QPalette.ColorRole.AlternateBase, card)
            pal.setColor(QPalette.ColorRole.WindowText, fg)
            pal.setColor(QPalette.ColorRole.Text, fg)
            self.setPalette(pal)
            from ui.helpers import set_dark_title_bar
            set_dark_title_bar(self, dark=is_dark)
        except Exception:
            pass

    def show_settled(self):
        """Map MainWindow at settled state with zero white/un-themed flash and pre-rendered layout."""
        self._apply_window_chrome()
        self.setWindowOpacity(0.0)
        self.setUpdatesEnabled(False)
        try:
            super().show()
            self.ensurePolished()
            if hasattr(self, "_overview_page") and self._overview_page is not None:
                self._overview_page.ensurePolished()
        finally:
            self.setUpdatesEnabled(True)
        self.repaint()
        from PySide6.QtCore import QEventLoop
        from PySide6.QtWidgets import QApplication
        QApplication.processEvents(
            QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
        self.setWindowOpacity(1.0)
        self._ever_shown = True
        # In front on open, not merely shown. raise_/activateWindow alone are
        # advisory on Windows when the foreground belongs to another process,
        # which is the normal case for a program starting up.
        from ui.helpers import force_foreground
        force_foreground(self)

    def show(self):
        self.show_settled()

    # ── UI ────────────────────────────────────────────────────────────────────

    def _setup_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        root = QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Sidebar
        sidebar = QFrame()
        sidebar.setFrameShape(QFrame.Shape.NoFrame)
        sidebar.setObjectName("sidebar")
        # Design 220 restores the classic sidebar footprint (original UI was
        # a fixed 220px); floor resists DPI downscale crush.
        _side_w = scaled(220, self, min_px=210)
        sidebar.setFixedWidth(_side_w)
        self._sidebar = sidebar
        sl = QVBoxLayout(sidebar)
        sl.setContentsMargins(0, 0, 0, 0)
        sl.setSpacing(0)

        self._sidebar_logo = QLabel(t("app.name").upper())
        self._sidebar_logo.setObjectName("sidebar_logo")
        self._sidebar_tagline = QLabel(t("app.tagline"))
        self._sidebar_tagline.setObjectName("sidebar_tagline")
        sl.addWidget(self._sidebar_logo)
        sl.addWidget(self._sidebar_tagline)
        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        sl.addWidget(sep)

        self._nav_defs = [
            ("nav.overview",  "◈"),
            ("nav.library",   "📚"),
            ("nav.sync",      "☁"),
            ("nav.backups",   "💾"),
            ("nav.settings",  "⚙"),
        ]
        for i, (key, icon) in enumerate(self._nav_defs):
            btn = NavButton(t(key), icon)
            btn.clicked.connect(lambda _, idx=i: self._switch_page(idx))
            self._nav_buttons.append(btn)
            sl.addWidget(btn)

        # Under Settings: the way back to a batch web search that was put away.
        # Not a page — click the search BatchProgressNotice to reopen the panel.
        # (Legacy NavButton removed: same done/total bar as Backup/Sync Tutti.)

        # Same idea for Add/Edit Game: ✕ during exe/web/detect shelves the
        # dialog. Several shelved dialogs can coexist — one NavButton each.
        self._shelved_adds_host = QWidget()
        self._shelved_adds_layout = QVBoxLayout(self._shelved_adds_host)
        self._shelved_adds_layout.setContentsMargins(0, 0, 0, 0)
        self._shelved_adds_layout.setSpacing(0)
        self._shelved_adds_host.setVisible(False)
        sl.addWidget(self._shelved_adds_host)
        # [{dlg, btn}, ...] — order matches sidebar top→bottom
        self._shelved_add_entries: list[dict] = []

        # Batch Backup/Sync Tutti + online title search: done/total + thin bar.
        from ui.widgets.batch_progress import BatchProgressNotice
        self._backup_batch_notice = BatchProgressNotice()
        self._sync_batch_notice = BatchProgressNotice()
        self._search_batch_notice = BatchProgressNotice()
        self._verify_batch_notice = BatchProgressNotice()
        self._search_batch_notice.set_activatable(True)
        self._search_batch_notice.activated.connect(self._show_game_search_panel)
        # Save-editor loads that were put away to the sidebar keep reporting
        # here; clicking one that finished reopens the loaded save's editor
        # (same idea as the search notice reopening its panel).
        self._cheats_load_notice = BatchProgressNotice()
        self._cheats_load_notice.set_activatable(True)
        self._cheats_load_notice.activated.connect(
            lambda _=False: self._reopen_shelved_load())
        sl.addWidget(self._backup_batch_notice)
        sl.addWidget(self._sync_batch_notice)
        sl.addWidget(self._search_batch_notice)
        sl.addWidget(self._verify_batch_notice)
        sl.addWidget(self._cheats_load_notice)

        sl.addStretch()

        # Credits button — just above the Online/Offline status
        self._credits_btn = QPushButton(t("credits.title"))
        self._credits_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._credits_btn.setFlat(True)
        self._credits_btn.clicked.connect(self._show_credits)
        self._credits_btn.setObjectName("credits_nav_btn")
        sl.addWidget(self._credits_btn)

        # Under Credits, but a page like any other: same NavButton, same
        # stack, same active highlight — only the position differs.
        self._cheats_nav_btn = NavButton(t("cheats.nav"), "🎲")
        _cheats_idx = 5
        self._cheats_nav_btn.clicked.connect(
            lambda _=False, idx=_cheats_idx: self._switch_page(idx))
        self._nav_buttons.append(self._cheats_nav_btn)
        sl.addWidget(self._cheats_nav_btn)

        # Bottom of the sidebar: online/id status on the left, and \u2014 sharing
        # that same corner \u2014 the P2P "receive a save" entry point on the
        # right, vertically centered against it, since both are about this
        # machine's identity to the outside world. Split into its own row
        # rather than two more stacked full-width labels so the button has
        # a natural, unobtrusive home instead of competing for space with
        # a nav button above.
        status_row = QWidget()
        status_row_lay = QHBoxLayout(status_row)
        status_row_lay.setContentsMargins(4, 0, 4, 0)
        status_row_lay.setSpacing(6)

        status_col = QVBoxLayout()
        status_col.setSpacing(0)
        status_col.setContentsMargins(0, 0, 0, 0)

        # While a game runs, its own icon (the controller when its program
        # has none) sits in front of its name; hidden the rest of the time.
        self._sidebar_status_icon = QLabel()
        self._sidebar_status_icon.setVisible(False)
        self._sidebar_status = QLabel(t("status.offline"))
        self._sidebar_status.setStyleSheet(
            f"color: {palette('text_muted')}; font-size: {scaled(10, self)}px; padding: 8px 16px 0 0;"
        )
        sidebar_status_row = QHBoxLayout()
        sidebar_status_row.setContentsMargins(0, 0, 0, 0)
        sidebar_status_row.setSpacing(0)
        sidebar_status_row.addWidget(self._sidebar_status_icon)
        sidebar_status_row.addWidget(self._sidebar_status, 1)
        status_col.addLayout(sidebar_status_row)

        mid = get_machine_id()[:8]
        self._machine_lbl = QLabel(f"ID: {mid}\u2026")
        self._machine_lbl.setObjectName("sidebar_machine")
        status_col.addWidget(self._machine_lbl)

        status_row_lay.addLayout(status_col, 1)

        self._p2p_receive_btn = QPushButton("\ud83d\udce5")
        self._p2p_receive_btn.setObjectName("toolbar_icon_btn")
        self._p2p_receive_btn.setFixedSize(scaled(28, self), scaled(28, self))
        self._p2p_receive_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._p2p_receive_btn.setToolTip(t("p2p.receive_button_tooltip"))
        self._p2p_receive_btn.clicked.connect(self._open_p2p_receive_dialog)
        status_row_lay.addWidget(self._p2p_receive_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        # Right after it: the friend list - people to write to and to hand a
        # transfer token to directly. It slides out of this sidebar (a toggle).
        self._p2p_friends_btn = QPushButton("\U0001F465")
        self._p2p_friends_btn.setObjectName("toolbar_icon_btn")
        self._p2p_friends_btn.setFixedSize(scaled(28, self), scaled(28, self))
        self._p2p_friends_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._p2p_friends_btn.setToolTip(t("p2p.friends_button_tooltip"))
        self._p2p_friends_btn.clicked.connect(lambda _=False: self._open_p2p_friends_panel())
        status_row_lay.addWidget(self._p2p_friends_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        # How many different friends have something unread: shown on the button
        # even while the list is locked (it says how many, not who).
        from ui.widgets.count_badge import CountBadge
        self._p2p_friends_badge = CountBadge(corner_of=self._p2p_friends_btn)

        sl.addWidget(status_row)

        root.addWidget(sidebar)

        # Content stack
        self._stack = QStackedWidget()
        self._stack.setObjectName("content_area")

        self._overview_page  = OverviewPage()
        self._library_page   = LibraryPage()
        self._sync_page      = SyncPage()
        self._backups_page   = BackupsPage()
        self._settings_page  = SettingsPage()
        # Cheats is built on first open — heavy editor UI unused by most sessions.
        self._cheats_page    = None

        for page in (self._overview_page, self._library_page,
                     self._sync_page, self._backups_page, self._settings_page):
            self._stack.addWidget(page)
        self._stack.addWidget(QWidget())  # cheats placeholder (index 5)

        root.addWidget(self._stack, 1)

        # Wire library page signals
        self._library_page.add_game_requested.connect(self._show_add_game)
        self._library_page.scan_folder_requested.connect(self._show_scan_folder)
        self._library_page.cheats_requested.connect(self._open_cheats_for)
        self._library_page.backup_requested.connect(
            lambda gid: self._backup_game(gid, check_unbacked=True))
        self._library_page.restore_requested.connect(self._restore_game_latest)
        self._library_page.remove_requested.connect(self._remove_game)
        self._library_page.edit_requested.connect(self._edit_game)
        self._library_page.sync_requested.connect(self._sync_game)
        self._library_page.launch_requested.connect(self._launch_game)
        self._library_page.review_provisional_requested.connect(self._show_provisional_paths_manager)
        self._library_page.review_details_requested.connect(self._review_unsynced_details)
        self._library_page.archived_edit_requested.connect(self._edit_archived_game)
        self._library_page.archived_add_requested.connect(self._add_archived_game)
        self._library_page.archived_delete_requested.connect(self._delete_archived_game)

        # Wire overview page signals
        # Overview's own backup button is the "active game" one (only ever
        # visible/wired to the game currently playing — see
        # OverviewPage._on_backup_active) — always in-game, never held back.
        self._overview_page.backup_requested.connect(self._backup_game)
        self._overview_page.backup_all_requested.connect(self._start_backup_all)
        self._overview_page.open_library.connect(lambda: self._switch_page(1))
        # Raised when the Overview has nothing to sync TO — see its _sync_all
        # and the provider label.
        self._overview_page.open_sync.connect(lambda: self._switch_page(2))
        self._overview_page.unknown_add_requested.connect(self._on_overview_unknown_add)
        self._overview_page.unknown_dismiss_requested.connect(self._on_suppress_overlay)
        self._overview_page.unknown_remove_requested.connect(self._on_unknown_trash)
        self._overview_page.refresh_all_requested.connect(self._on_refresh_all_pages)

        # Wire backups page signals
        self._backups_page.backup_requested.connect(
            lambda gid: self._backup_game(gid, check_unbacked=True))
        self._backups_page.sync_requested.connect(self._sync_game)
        self._backups_page.backup_then_sync_requested.connect(
            self._backup_then_sync)
        self._backups_page.backup_all_requested.connect(self._start_backup_all)
        self._backups_page.restore_requested.connect(self._restore_game_by_id)
        self._backups_page.manual_paths_requested.connect(self._show_manual_path_dialog)
        self._backups_page.paths_dropped.connect(
            lambda paths: self._show_manual_path_dialog(dropped=paths))
        # Manual "Verifica Backup" runs on a worker thread; surface it in the
        # sidebar so the UI keeps working while the sweep runs.
        self._backups_page.verify_started.connect(self._on_verify_batch_started)
        self._backups_page.verify_progress.connect(self._on_verify_batch_progress)
        self._backups_page.verify_finished.connect(self._on_verify_batch_finished)

        # Sync batch progress (orchestrator → sidebar)
        orch = get_orchestrator()
        orch.batch_progress.connect(self._on_sync_batch_progress)
        orch.batch_finished.connect(self._on_sync_batch_finished)

        # Settings
        self._settings_page.hotkey_changed.connect(self._update_hotkey)
        self._settings_page.settings_saved.connect(self._export_config_soon)
        self._settings_page.hotkeys_reload.connect(self._setup_hotkeys)
        self._settings_page.theme_changed.connect(self._on_theme_changed)
        get_config().config_changed.connect(self._on_live_tracking_setting)

        # Status bar
        self._status_bar = QStatusBar()
        self.setStatusBar(self._status_bar)
        self._status_bar.showMessage(t("status.ready"))

        self._switch_page(0)

        # Orphanize legacy Aggiungi-percorso stubs once BackupManager exists.
        QTimer.singleShot(200, self._migrate_manual_path_stubs)
        # Backups that still carry a title the game no longer has (renamed by
        # an older version) take the current one, so every list shows it.
        QTimer.singleShot(600, self._retitle_backups_from_library)
        # Resume unfinished Backup/Sync Tutti / Aggiunta multipla after UI is up.
        QTimer.singleShot(400, self._resume_pending_batch_jobs)
        # Re-apply fonts/chrome when the window moves to another monitor
        # (resolution_scale follows availableGeometry width).
        QTimer.singleShot(0, self._install_dpi_change_watch)
        # Automated background memory upkeep. The interval comes from the
        # machine's capability tier and is re-read on every tick (the tier
        # itself is cached ~45s), the same way the process monitor re-reads
        # its own — a fixed interval set once at construction could never
        # follow a machine whose free RAM changed.
        from core.concurrency import memory_sweep_interval_s
        self._auto_memory_trim_timer = QTimer(self)
        self._auto_memory_trim_timer.setInterval(memory_sweep_interval_s() * 1000)
        self._auto_memory_trim_timer.timeout.connect(self._on_auto_memory_trim_tick)
        self._auto_memory_trim_timer.start()

        # Archives (folders handed over without adding the game to the
        # library) re-check on a minute cadence the user sets per archive.
        # ONE timer for all of them, not one each: the tick is a cheap
        # "is anything due" question, and a timer per archive would be a new
        # QObject per folder the user ever pinned.
        self._archive_timer = QTimer(self)
        self._archive_timer.setInterval(self._ARCHIVE_TICK_MS)
        self._archive_timer.timeout.connect(self._on_archive_tick)
        self._archive_timer.start()

        self._ui_scale_reapply_timer = QTimer(self)
        self._ui_scale_reapply_timer.setSingleShot(True)
        self._ui_scale_reapply_timer.setInterval(200)
        self._ui_scale_reapply_timer.timeout.connect(self._reapply_ui_scale)
        self._last_ui_scale = None

        # Stage 2 background cleanup timer (2 minutes after minimizing or traying)
        self._stage2_idle_threads_timer = QTimer(self)
        self._stage2_idle_threads_timer.setSingleShot(True)
        self._stage2_idle_threads_timer.setInterval(120_000)
        self._stage2_idle_threads_timer.timeout.connect(self._on_stage2_threads_cleanup)

    # How long after the window first appears the one-shot startup trim
    # waits. Long enough for the first paint, the theme build and the initial
    # page to settle; short enough that the startup garbage is handed back
    # before the user has done anything that would need it again.
    _STARTUP_TRIM_DELAY_MS = 4_000

    def setVisible(self, visible: bool):
        # Coming back from the tray: the monitors may have changed while the
        # window was away, and nothing resized it then (only visible windows
        # follow a scale change). Fit it to the scale in force BEFORE it
        # appears, rather than showing the old size and correcting it.
        if visible and not self.isVisible():
            try:
                self.fit_geometry_to_scale()
            except Exception:
                logger.debug("Could not fit the window to the current scale", exc_info=True)
        super().setVisible(visible)

    def fit_geometry_to_scale(self, target: "float | None" = None) -> None:
        """Make the window's size match the UI scale now in force.

        Every size in the window is multiplied by ui_scale, so a size means
        nothing without the scale it was set at. ``_geometry_scale`` is that
        scale. A scale change while the window is visible resizes it by the
        ratio (scale_all_top_level_windows → here); one that happens while it
        is HIDDEN in the tray changes nothing, so the ratio is applied from the
        scale the size really belongs to when the window next appears. Ratios
        are never taken against ``_last_ui_scale``: that value advances through
        every change whether or not the window followed, and a window that was
        skipped on the way down was multiplied by the whole climb on the way
        back up — hence a window far too big after the tray.
        """
        from ui.helpers import ui_scale, scale_window_geometry
        cur = float(target) if target else float(ui_scale(self))
        base = getattr(self, "_geometry_scale", None)
        if not base or base <= 0:
            self._geometry_scale = cur
            return
        if abs(cur - base) < 0.02:
            return
        if not self.isMaximized():
            logger.info(f"Main window size follows the scale {base:.2f} -> {cur:.2f}")
            scale_window_geometry(self, base, cur)
        self._geometry_scale = cur

    def showEvent(self, event):
        super().showEvent(event)
        if hasattr(self, "_wired_screen_ids"):          # the start-up wiring has run
            self._wire_host_window()
        # (every show: out of the tray, back from minimised. The first one, right after start-up,
        # is too soon after the start-up's own look for a request to be answered)
        from ui import data_guard
        data_guard.request("shown")
        if hasattr(self, "_stage2_idle_threads_timer"):
            self._stage2_idle_threads_timer.stop()
        if getattr(self, "_overview_page", None) is not None and getattr(self, "_current_page_index", 0) == 0:
            try:
                if not self._overview_page._ts_timer.isActive():
                    self._overview_page._ts_timer.start()
                if getattr(self._overview_page, "_dirty_while_hidden", False):
                    self._overview_page.refresh_on_enter()
            except Exception:
                pass
        try:
            from ui.helpers import set_dark_title_bar
            from ui.styles.theme import get_theme_manager
            set_dark_title_bar(self, dark=get_theme_manager().is_dark())
        except Exception:
            pass
        # showEvent runs on EVERY show — restoring from the tray, coming back
        # from minimised. The startup trim is a one-shot, so it is armed here
        # behind a flag rather than in __init__: at construction time there is
        # no first paint to wait for yet.
        if not getattr(self, "_startup_trim_armed", False):
            self._startup_trim_armed = True
            QTimer.singleShot(self._STARTUP_TRIM_DELAY_MS,
                              self._on_startup_trim)

    def _on_startup_trim(self):
        """Hand back what starting up needed and nothing since will touch.

        Import machinery, the stylesheet parse, the splash, the first theme
        build and the library JSON all leave pages in the working set that
        are dead by the time the window is up. The periodic sweep would get
        there eventually — a minute at best, and its deep pass much later —
        which is a long time to hold memory nobody will read again.

        Deliberately not run any earlier: a trim while the library load is
        still walking is the mistake already made (and fixed) on the refresh
        button, where it threw away the covers the load was about to need.
        If work is still in flight the sweep's own pacing takes it from here
        rather than this rescheduling itself — the point is one cheap
        one-shot, not another timer with its own retry policy.
        """
        try:
            if self._heavy_work_in_flight():
                logger.debug("Startup trim skipped: work in flight")
                return
            import time as _t   # [DIAG]
            _t0 = _t.perf_counter()   # [DIAG]
            from ui.helpers import trim_process_memory
            trim_process_memory()
            _ms = (_t.perf_counter() - _t0) * 1000   # [DIAG]
            logger.info(f"[DIAG] startup_trim: FULL sweep total={_ms:.2f}ms")   # [DIAG]
        except Exception:
            logger.debug("Startup trim failed", exc_info=True)

    # How often the archive scheduler asks "is anything due". The interval
    # the user sets is per archive and in minutes, so the tick only has to be
    # fine enough not to overshoot the smallest of them by much.
    _ARCHIVE_TICK_MS = 60_000

    def _on_archive_tick(self):
        """Re-back-up archives whose own interval has elapsed.

        Nothing else in the app would ever back these up: they have no
        library entry, so no per-game timer and no exit hook. Skipped while
        heavy work is in flight for the same reason the memory sweep is —
        a backup walking save trees does not want another one alongside it.
        """
        try:
            if self._heavy_work_in_flight():
                return
            from core.backup import get_backup_manager
            mgr = get_backup_manager()
            due = mgr.archives_due_for_backup()
            if not due:
                return
        except Exception:
            logger.debug("Archive scheduler could not run", exc_info=True)
            return

        import threading

        def _work():
            done = 0
            for game_id in due:
                # Read the name BEFORE the backup: the notification needs it,
                # and asking afterwards is one more index read per archive.
                name = ""
                try:
                    existing = mgr.get_backups_for_game(game_id)
                    if existing:
                        name = max(existing, key=lambda b: b.created_dt).game_name
                except Exception:
                    pass
                try:
                    created, detail = mgr.rebackup_archive(game_id)
                except Exception as e:
                    logger.warning("Archive re-backup failed for %s: %s", game_id, e)
                    mgr._mark_archive_checked(game_id, error=str(e)[:200])
                    continue
                # "source unavailable" is the normal case — an external drive
                # that is not mounted. Recorded on the archive so the panel
                # can say why, never raised as an app failure.
                mgr._mark_archive_checked(game_id, error="" if created else detail)
                if created:
                    done += 1
                    # Say so, exactly as a backup started by hand does. A
                    # backup this scheduler writes is a real backup: it is
                    # the only kind the user never sees happen, so silence
                    # here meant the recurring check gave no sign it was
                    # working at all. Nothing is announced when the folder
                    # was unchanged or unreachable — those are not backups.
                    self.archive_backup_done.emit(game_id, name or game_id)
            if done:
                logger.info("Archive scheduler: %d archive(s) backed up", done)

        threading.Thread(target=_work, name="savesync-archive-backup",
                         daemon=True).start()

    def _on_archive_backup_done(self, game_id: str, name: str):
        """A scheduled archive re-backup wrote a new backup.

        Announced the way a manual one is, honouring the same setting — and
        then sent up, honouring the OTHER one. "Sync after backup" is a rule
        about backups, not about library games: an archive that quietly
        re-read itself every half hour and never left the machine was the
        one kind of backup the rule passed over.
        """
        try:
            self._status_bar.showMessage(
                t("notifications.backup_created", game=name), 5000)
            if self._overlay and get_config().get("show_overlay_on_backup", True):
                self._overlay.show_backup_done(name)
        except RuntimeError:
            pass
        if game_id and get_config().get("auto_sync_after_backup", True):
            try:
                logger.info("Auto-syncing after the scheduled backup of %s", name)
                self._sync_archive(game_id)
            except Exception:
                logger.debug("auto-sync after an archive backup failed",
                             exc_info=True)

    def _heavy_work_in_flight(self) -> bool:
        """True while the app is doing work that WANTS the memory it holds.

        Backing up a game walks its save tree, verifying archives re-reads
        every zip, syncing holds a payload per job — none of them are helped
        by a sweep that throws away caches and hands the working set back
        underneath them, and the CPU is spoken for too. Playing counts for
        the same reason.
        """
        try:
            from core.monitor import get_monitor
            if get_monitor().currently_playing():
                return True
        except Exception:
            pass
        if getattr(self, "_backup_inflight", None) or getattr(self, "_backup_job_queue", None):
            return True
        try:
            from core.self_checks import is_running as _checks_running
            if _checks_running():
                return True
        except Exception:
            pass
        try:
            # A separate singleton that may not be connected — never assume
            # its internals are there.
            from sync import get_orchestrator
            orch = get_orchestrator()
            if getattr(orch, "_syncing_games", None) or getattr(orch, "_sync_job_queue", None):
                return True
        except Exception:
            pass
        for thread_attr in ("_auto_export_thread", "_update_check_thread", "_verify_thread"):
            t = getattr(self, thread_attr, None)
            if t is not None and getattr(t, "is_alive", lambda: False)():
                return True
        # Batch online game search (covers + metadata over the library).
        # It runs whether its panel is open, minimised, or closed to just a
        # sidebar notice, and it writes into the library and the cover
        # cache — exactly what a sweep would pull out from under it.
        runner = getattr(self, "_search_runner", None)
        if runner is not None and getattr(runner, "running", False):
            return True
        # Pictures that outlived an Add/Edit Save: no dialog holds them any more,
        # but they are still writing into the cover cache and the library.
        from ui.dialogs.picture_batch import late_pictures_running
        if late_pictures_running():
            return True
        return self._shelved_work_running()

    def _has_active_or_pending_dialogs(self) -> bool:
        """True if there are shelved dialogs or visible child dialogs with pending search/scan results."""
        if bool(getattr(self, "_shelved_add_entries", None)):
            return True
        try:
            for widget in QApplication.topLevelWidgets():
                if widget is not self and widget.isVisible():
                    from PySide6.QtWidgets import QDialog
                    if isinstance(widget, QDialog):
                        return True
        except Exception:
            pass
        return False

    def _on_window_minimized_or_hidden(self):
        """Stage 1 cleanup: Immediate light trim on minimize (Linux/Windows) or close to tray.
        Keeps UI widgets, documents, and dialogs intact for 0 ms resume. Starts 2-minute Stage 2 timer."""
        if hasattr(self, "_stage2_idle_threads_timer"):
            self._stage2_idle_threads_timer.stop()
            self._stage2_idle_threads_timer.start()
        # Stop overview recurring background timers while window is minimized/in tray
        if getattr(self, "_overview_page", None) is not None:
            try:
                self._overview_page._ts_timer.stop()
                self._overview_page._debounce.stop()
            except Exception:
                pass
        if self._heavy_work_in_flight():
            logger.info("[DIAG] stage1_minimize: SKIPPED (heavy work in flight)")   # [DIAG]
        elif getattr(self, "_reopened_mid_game", False) and self._is_game_running():
            # The one deliberate exception to "never while a game is
            # running": this window was manually brought up mid-session and
            # is going away again, so whatever IT allocated (rebuilt pages,
            # freshly decoded covers) is safe and worth freeing now rather
            # than waiting for the game to exit. full=True — the same call
            # already made at game launch itself, alongside the game
            # process, so it's known-safe to run while one is active.
            self._reopened_mid_game = False
            try:
                import time as _t   # [DIAG]
                _t0 = _t.perf_counter()   # [DIAG]
                from ui.helpers import clear_view_cache, trim_process_memory
                clear_view_cache()
                trim_process_memory(full=True)
                _ms = (_t.perf_counter() - _t0) * 1000   # [DIAG]
                logger.info(f"[DIAG] stage1_minimize: FULL sweep (mid-game reopen close) total={_ms:.2f}ms")   # [DIAG]
            except Exception:
                pass
        elif not self._is_game_running():
            try:
                import time as _t   # [DIAG]
                _t0 = _t.perf_counter()   # [DIAG]
                from ui.helpers import clear_view_cache, trim_process_memory
                clear_view_cache()
                trim_process_memory(full=False)
                _ms = (_t.perf_counter() - _t0) * 1000   # [DIAG]
                logger.info(f"[DIAG] stage1_minimize: LIGHT sweep total={_ms:.2f}ms")   # [DIAG]
            except Exception:
                pass

    def _on_stage2_threads_cleanup(self):
        """Stage 2 cleanup (after 2 minutes not focused — hidden/minimized,
        or just visible but unfocused, same "not on focus" signal Stage 3's
        _is_unattended treats as valid, at this shorter threshold):
        Drains non-essential background threads, purges cover pixmap caches, and releases working set.
        Protected: active operations, open/shelved search dialogs, loaded cheat save."""
        if self._heavy_work_in_flight() or self._is_game_running() or self._has_active_or_pending_dialogs():
            logger.info("[DIAG] stage2_idle: SKIPPED (heavy work, game running, or active dialogs)")   # [DIAG]
            return
        try:
            import time as _t   # [DIAG]
            _t0 = _t.perf_counter()   # [DIAG]
            from ui.widgets.game_items import trim_cover_cache
            from ui.helpers import clear_view_cache, trim_process_memory
            clear_view_cache()
            trim_cover_cache()
            trim_process_memory(full=False)
            _ms = (_t.perf_counter() - _t0) * 1000   # [DIAG]
            logger.info(f"[DIAG] stage2_idle: MEDIUM sweep total={_ms:.2f}ms")   # [DIAG]
        except Exception:
            logger.debug("Stage 2 cleanup failed", exc_info=True)

    def _shelved_work_running(self) -> bool:
        """True while a dialog shelved into the sidebar is still working.

        Minimising an operation does not make it stop — a shelved folder scan
        is still walking hundreds of directories on a worker thread. The
        batch notices (backup, sync, verify) were already accounted for; the
        shelved dialogs were the half of the sidebar that wasn't, so a sweep
        could purge caches out from under one.

        Per ENTRY, never per list. A dialog stays in _shelved_add_entries
        after its work finishes, until the user reopens it — counting the
        list would let one shelve-and-forget disable the sweep for the whole
        session. The predicate differs by dialog: Add/Edit answers
        _has_shelvable_work(), the scan and manual-path dialogs carry their
        QThreads directly.
        """
        for entry in getattr(self, "_shelved_add_entries", ()) or ():
            dlg = entry.get("dlg")
            if dlg is None:
                continue
            try:
                has_work = getattr(dlg, "_has_shelvable_work", None)
                if callable(has_work):
                    if has_work():
                        return True
                    continue
                for attr in ("_worker", "_store_worker"):
                    worker = getattr(dlg, attr, None)
                    if worker is not None and worker.isRunning():
                        return True
            except RuntimeError:
                continue      # dialog already destroyed — nothing running
        return False

    def _is_game_running(self) -> bool:
        """True if any game is currently being played."""
        try:
            from core.monitor import get_monitor
            m = get_monitor()
            if m.has_running_game():
                return True
            with m._data_lock:
                if any(v is not None for v in m._tracked.values()):
                    return True
                if bool(m._game_sessions):
                    return True
        except Exception:
            pass
        if bool(getattr(self, "_live_tracking_timers", None)):
            return True
        if bool(getattr(self, "_ingame_backup_timers", None)):
            return True
        if bool(getattr(self, "_pending_unknown", None)):
            return True
        return bool(getattr(self, "_hidden_for_game", False))

    def _on_auto_memory_trim_tick(self):
        """Periodic background memory upkeep — Stage 3 only.

        Stage 1 (light, on minimize — _on_window_minimized_or_hidden) and
        Stage 2 (medium, full=False, 2 min after losing focus —
        _on_stage2_threads_cleanup) are both separate, event-driven
        mechanisms, untouched by this. This recurring tick's only job is
        Stage 3 (full=True): game start and exit already trigger it
        directly (see _on_game_launched / _on_game_exited), and the mid-
        session UI reopen-then-close case is handled in
        _on_window_minimized_or_hidden (_reopened_mid_game). What's left
        for THIS tick to catch, on a fixed cadence, is the other two
        Stage 3 triggers:
          - the user has been unattended for the idle threshold they set
            in Settings (idle_after_minutes), or
          - memory pressure is not ok — checked regardless of idle time.
            No separate "is SaveSync focused" gate needed here:
            _heavy_work_in_flight() (checked below, with an early return)
            already covers "a queue is going on" via _backup_job_queue /
            _sync_job_queue, with no regard for window focus — SaveSync
            can be unfocused in the background while a queue is still
            actively running, and that's already caught before this point.
        A running game stops the timer outright — nothing here needs to
        catch that case, game exit already restarts it right after.

        Three passes, in increasing cost:

        - a CHEAP pass every tick (light_memory_sweep: dead scaled-widget
          rows, idle watcher indices — nothing decoded is discarded, and
          nothing is handed back to the OS);
        - a MEDIUM pass (trim_process_memory(full=False): clears the light
          view cache and hands the working set back — EmptyWorkingSet /
          malloc_trim — but KEEPS decoded covers and the loaded save)
          while the app is simply in use, every deep_sweep_after_sweeps()
          attended ticks. Without this a session that never goes idle just
          keeps climbing; the working-set call itself is a near-free
          syscall and re-decodes nothing, so it is safe to run attended;
        - the DEEP pass (full trim: covers, gc, working set) when RAM is
          tight (any time) or the person is away. While they STAY away it
          repeats every deep_sweep_after_sweeps() idle ticks — one sweep at
          minute one does not hold on a machine left for hours — but never
          on a fixed schedule while someone is at the window, since
          dropping decoded covers under them is the one cost this must not
          pay speculatively.

        The interval drifts from memory_sweep_interval_s() up towards
        memory_sweep_max_interval_s() while ticks keep finding nothing, and
        snaps back to the floor the moment one does real work, so a quiet
        app stops waking every minute. Any dialog or shelved task open
        holds the medium and deep passes off until it closes.
        """
        from core.concurrency import (memory_sweep_interval_s,
                                      memory_sweep_max_interval_s,
                                      memory_pressure, deep_sweep_after_sweeps)
        from ui.helpers import trim_process_memory, light_memory_sweep
        import time as _t   # [DIAG]
        _t0 = _t.perf_counter()   # [DIAG]

        floor_ms = memory_sweep_interval_s() * 1000
        ceil_ms = memory_sweep_max_interval_s() * 1000
        timer = self._auto_memory_trim_timer

        if self._is_game_running():
            timer.stop()
            _ms = (_t.perf_counter() - _t0) * 1000   # [DIAG]
            logger.info(f"[DIAG] memory_trim_tick: STOPPED (game running) total={_ms:.2f}ms")   # [DIAG]
            return

        # Heavy work (backup scan, archive verify, sync) — leave it alone,
        # retry next tick without disturbing the interval.
        if self._heavy_work_in_flight():
            if not timer.isActive():
                timer.start(floor_ms)
            _ms = (_t.perf_counter() - _t0) * 1000   # [DIAG]
            logger.debug(f"[DIAG] memory_trim_tick: BAIL (heavy-work) total={_ms:.2f}ms")   # [DIAG]
            return

        unattended = self._is_unattended()
        pressure = memory_pressure()
        redeep_every = deep_sweep_after_sweeps()
        if unattended:
            self._sweeps_since_deep += 1
        else:
            # Attended: arm the deep counter so the first tick after they
            # leave deep-sweeps straight away.
            self._sweeps_since_deep = redeep_every

        # Cheap pass, every tick. Safe at the short cadence (see its
        # docstring); its return count drives the backoff below.
        try:
            reclaimed = light_memory_sweep()
        except Exception:
            reclaimed = 0
            logger.debug("light_memory_sweep failed", exc_info=True)

        # Deep pass: RAM tight (any time, retried every tick while it
        # persists), or the person is away — first tick, then again every
        # redeep_every idle ticks for as long as they stay away.
        #
        # Held off while an Add/Edit/scan dialog is open (or shelved and
        # still working): a full trim wipes the built pages and pages out
        # the search/scan results the user walked away from mid-task and
        # expects to find intact. _heavy_work_in_flight() above already
        # covers the batch search, backups and sync; this covers the rest.
        # The counter keeps climbing while held off, so the moment they
        # finish the deferred sweep runs.
        pressure_bad = (pressure != "ok")
        want_deep = pressure_bad or (unattended
                                     and self._sweeps_since_deep >= redeep_every)
        # MEDIUM (full=False): attended, pressure ok. Hands the working set
        # back to the OS but keeps decoded covers and the loaded save — so
        # RSS stops climbing during ordinary use, with none of the re-decode
        # cost that makes the deep pass attended-unsafe. Wall clock:
        # redeep_every sweep-floor-lengths since the last hand-back
        # (~8-10 min), regardless of how far the tick interval has drifted.
        import time as _tmod
        _now_mono = _tmod.monotonic()
        medium_due_s = redeep_every * memory_sweep_interval_s()
        want_medium = (not want_deep and not unattended
                       and _now_mono - self._last_working_set_mono >= medium_due_s)
        dialogs = self._has_active_or_pending_dialogs()
        deferred = (want_deep or want_medium) and dialogs
        do_deep = want_deep and not dialogs
        do_medium = want_medium and not dialogs
        deep_ran_full = False
        if do_deep:
            # "Unattended" (see _is_unattended) also fires the moment this
            # window merely isn't the focused one, even sitting fully on
            # screen with the person right there, actively doing something
            # else. Dropping decoded covers / wiping pages on THAT premise
            # forces an immediate, visible repaint of content nobody asked
            # to change — wasted work, and a flicker they can catch out of
            # the corner of their eye. Only worth that cost when the window
            # genuinely shows nothing right now (hidden/minimized), the
            # person is actually away from the PC (not just this window),
            # or memory pressure makes it worth paying regardless.
            deep_ran_full = pressure_bad or self._deep_clear_is_visually_free()
            self._last_working_set_mono = _now_mono
            try:
                if deep_ran_full:
                    self._sweeps_since_deep = 0
                    self._release_idle_documents(force_all=True)
                    trim_process_memory(full=True)
                else:
                    # Due, but not yet safe to touch what's on screen. Every
                    # OTHER page is off screen regardless of whether this one
                    # is — wiping those is free, only the visible one has to
                    # wait. Leave _sweeps_since_deep where it is, so the full
                    # pass (and the visible page with it) is re-tried, and
                    # the interval kept at the floor below, every tick until
                    # it actually can run.
                    self._release_idle_documents(force_all=True, skip_current=True)
                    trim_process_memory(full=False)
            except Exception:
                logger.debug("Background deep sweep failed", exc_info=True)
        elif do_medium:
            self._last_working_set_mono = _now_mono
            try:
                trim_process_memory(full=False)
            except Exception:
                logger.debug("Background medium sweep failed", exc_info=True)

        # A tick that did real work resets to the floor; a barren one
        # drifts towards the ceiling. setInterval() restarts the running
        # timer from zero in Qt6 — which is what we want — so nothing
        # calls start() after it on the normal path.
        did_work = do_deep or do_medium or reclaimed > 0
        cur = timer.interval() or floor_ms
        new = floor_ms if did_work else min(ceil_ms, int(cur * 1.5))
        if new != timer.interval():
            timer.setInterval(new)
        if not timer.isActive():
            timer.start(new)

        _ms = (_t.perf_counter() - _t0) * 1000   # [DIAG]
        if do_deep and deep_ran_full:
            _why = "pressure" if pressure_bad else "away"   # [DIAG]
            logger.info(f"[DIAG] memory_trim_tick: DEEP ({_why} "
                        f"pressure={pressure}) reclaimed={reclaimed} "
                        f"next={new // 1000}s total={_ms:.2f}ms")   # [DIAG]
        elif do_deep:
            logger.info(f"[DIAG] memory_trim_tick: DEEP held back (on screen, "
                        f"not genuinely away) — working set only "
                        f"next={new // 1000}s total={_ms:.2f}ms")   # [DIAG]
        elif do_medium:
            logger.info(f"[DIAG] memory_trim_tick: MEDIUM (working set, "
                        f"covers kept) reclaimed={reclaimed} "
                        f"next={new // 1000}s total={_ms:.2f}ms")   # [DIAG]
        elif deferred:
            logger.info(f"[DIAG] memory_trim_tick: sweep deferred (dialog/task open) "
                        f"next={new // 1000}s total={_ms:.2f}ms")   # [DIAG]
        elif reclaimed:
            logger.info(f"[DIAG] memory_trim_tick: light reclaimed={reclaimed} "
                        f"next={new // 1000}s total={_ms:.2f}ms")   # [DIAG]
        else:
            logger.debug(f"[DIAG] memory_trim_tick: idle next={new // 1000}s "
                         f"total={_ms:.2f}ms")   # [DIAG]

    # Fallback for "how long counts as not working with SaveSync". The real
    # value is the user's own idle_after_minutes — this is only what answers
    # while the config cannot be read.
    _UNATTENDED_FALLBACK_S = 600

    @property
    def _UNATTENDED_AFTER_S(self) -> float:
        """Seconds of not using SaveSync before its upkeep may run.

        A setting rather than a constant, because the cost of getting it wrong
        falls on the user and nobody else can weigh it: the deep sweep hands
        back the loaded save and the decoded covers, so being called idle too
        eagerly means putting SaveSync aside for a minute to look something up
        and coming back to a page that has to build itself again. Ten minutes
        by default — long enough that a quick detour is not mistaken for
        leaving, short enough that a real absence is noticed while it lasts.
        """
        try:
            return max(1, int(get_config().get("idle_after_minutes", 10))) * 60.0
        except Exception:
            return float(self._UNATTENDED_FALLBACK_S)

    def _is_unattended(self) -> bool:
        """True when the person is not working with SaveSync right now.

        Idle used to mean, in effect, "the window is out of sight" — the deep
        sweeps were hung off minimising and off closing to the tray. That is
        the wrong question. Whether a window is on screen says nothing about
        whether anybody is looking at it: SaveSync can sit visible on a second
        monitor untouched all evening, which is the best possible moment to do
        the expensive upkeep, and it can be tucked in the tray while the user
        is actively waiting on a backup it is running.

        So the test is about the PERSON, in three ways, any of which is enough:

        1. Nobody has touched the machine at all for _UNATTENDED_AFTER_S.
           They are not at the PC. This is the case the old rule missed
           entirely, and the one the window state can never detect.
        2. The window is hidden or minimised — kept, because it is still a
           perfectly good signal, just no longer a required one.
        3. On screen, but no window of ours has been the active one for
           _UNATTENDED_AFTER_S: they are working in something else. The delay
           is what keeps a glance at the browser and back from counting.
        """
        import time as _time
        from ui.helpers import system_idle_seconds
        idle = system_idle_seconds()
        if idle >= 0.0 and idle >= self._UNATTENDED_AFTER_S:
            return True
        try:
            if not getattr(self, "_ever_shown", False):
                # Still starting up: the window has never been on screen yet,
                # so "not visible" here does not mean put away, it means not
                # arrived. Reading it as idle would aim the expensive sweep at
                # precisely the moment the covers and caches are being FILLED,
                # and throw them out from under the pages building them.
                return False
            if self.isVisible() and not self.isMinimized() and QApplication.activeWindow() is not None:
                return False        # a window of ours is in use right now
        except RuntimeError:
            return False
        # Not currently in use — whether hidden, minimized, or just visible
        # but unfocused, the same delay applies either way: unattended once
        # it's been _UNATTENDED_AFTER_S since a window of ours was last the
        # active one. Hidden/minimized used to short-circuit straight to
        # True here with no wait at all — a real bug against "full after
        # the idle time set by the user": it fired the very next tick after
        # minimizing, before that idle time had actually elapsed. Being
        # hidden is still kept as a real signal, per the reasoning above —
        # it's just no longer an instant one.
        # Seeded in __init__, so "we have only just started" counts as
        # attended for the first _UNATTENDED_AFTER_S rather than as idle.
        # Treating it as idle was worse than wrong: startup is exactly when
        # the covers and caches are being filled, and an upkeep tick landing
        # in that window would have thrown them straight back out again.
        last = getattr(self, "_last_active_mono", None)
        if last is None:
            return False
        return (_time.monotonic() - last) >= self._UNATTENDED_AFTER_S

    def _deep_clear_is_visually_free(self) -> bool:
        """True when dropping decoded covers / wiping pages costs nothing
        VISIBLE right now — nobody could actually see the rebuild that
        follows.

        A narrower question than _is_unattended(): that one also returns
        True the moment this window merely isn't the FOCUSED one, even
        while it sits fully on screen and the person is right there, doing
        something else — SaveSync visible on a second monitor, or just not
        the window they clicked into for the last ten minutes. Wiping pages
        on that premise forces an immediate, visible repaint of content
        that hasn't actually changed. Free only when either nothing is on
        screen to repaint (hidden/minimized) or the person is genuinely away
        from the PC altogether, not merely away from this one window.
        """
        from ui.helpers import system_idle_seconds
        idle = system_idle_seconds()
        if idle >= 0.0 and idle >= self._UNATTENDED_AFTER_S:
            return True             # away from the PC, not just this window
        try:
            return not self.isVisible() or self.isMinimized()
        except RuntimeError:
            return True             # window torn down — nothing to repaint

    def _release_idle_documents(self, force_all: bool = False,
                                skip_current: bool = False):
        """Wipe all built pages and loaded documents so memory drops to minimum.
        Protected: does not wipe CheatsPage if a save is loaded unless force_all is True (deep idle / game start/exit).

        *skip_current*: leave whichever page self._stack is actually showing
        alone. Every OTHER page is off screen regardless — wiping those
        costs nothing visible, it's only the one currently painted that a
        wipe-and-rebuild would flash. Used by the periodic memory tick when
        it isn't safe to disturb what's on screen (see
        _deep_clear_is_visually_free) but the other, unseen pages are still
        worth freeing.
        """
        if not force_all and self._has_active_or_pending_dialogs():
            return

        current = None
        if skip_current:
            try:
                current = self._stack.currentWidget()
            except (RuntimeError, AttributeError):
                current = None

        for page in (getattr(self, "_overview_page", None),
                     getattr(self, "_library_page", None),
                     getattr(self, "_sync_page", None),
                     getattr(self, "_backups_page", None),
                     getattr(self, "_settings_page", None)):
            if page is None or page is current:
                continue
            wipe = getattr(page, "wipe_and_reload", None)
            if callable(wipe):
                try:
                    wipe()
                except Exception:
                    logger.debug(
                        f"wipe_and_reload failed for {type(page).__name__}",
                        exc_info=True)
        if getattr(self, "_cheats_page", None) is not None and self._cheats_page is not current:
            try:
                has_doc = getattr(self._cheats_page, "has_loaded_document", lambda: False)()
                # Never out from under someone who is in it: a game starting or
                # exiting is no reason to close the save they have open or drop
                # the load they are waiting on. Hidden (SaveSync goes to the tray
                # for the game) the page is fair game, as before.
                in_use_now = (self._cheats_page.isVisible()
                              and self._cheats_page.in_use())
                if (not has_doc or force_all) and not in_use_now:
                    self._cheats_page.wipe_and_reload()
            except Exception:
                logger.debug("wipe_and_reload failed for CheatsPage",
                             exc_info=True)
        # Flush Qt deferred deletions immediately so C++ widget memory is freed
        try:
            QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        except Exception:
            pass

    def _install_dpi_change_watch(self):
        """Event-driven DPI/scale change detection (Qt screen signals).

        Windows scaling changes (Settings → Display → Scale) re-perceive the
        screens: Qt then emits dots-per-inch signals on the affected QScreen
        (see _wire_dpi_screens for the per-binding set). The previous
        attempt listened to ``primaryScreenChanged`` / window ``screenChanged``
        — those only fire on monitor changes, never on a scaling change, which
        is why the 5 s poll was bolted on as the real detector.

        The 30 s safety poll was REMOVED: when the app hops screens quickly
        (a TV plugged in and out) the poll could re-apply a stale scale
        right after the signals already fixed it, leaving the UI painted in
        a mirrored/stale version until the next interaction — the Qt screen
        signals are the whole detector now."""
        from ui.helpers import ui_scale
        self._last_ui_scale = ui_scale(self)
        app = QApplication.instance()
        if app is None:
            return
        self._wired_screen_ids: set[int] = set()
        self._wire_dpi_screens(app.screens())
        app.screenAdded.connect(self._on_screen_added)
        app.screenRemoved.connect(self._on_screen_removed)
        # A graphics card deciding which monitor is primary — an AV receiver
        # waking up and briefly taking the role before it hands back — moves
        # no window and changes no DPI, so neither screenChanged nor the
        # dots-per-inch signals fire. But the scale IS read from the primary
        # screen's work area when there is no widget to ask, so the app was
        # left sized for whichever monitor happened to answer first.
        try:
            app.primaryScreenChanged.connect(self._on_primary_screen_changed)
        except Exception:
            logger.debug("primaryScreenChanged unavailable", exc_info=True)
        self._wire_host_window()

    def _wire_host_window(self):
        """Connect the main window's OWN screen / DPI signals. Keyed on the QWindow: the native window is dropped and made
        again when the app is shown over a game in exclusive fullscreen and put back (ui.exclusive_app), and the signals of
        the old one die with it - so this runs again from every show."""
        wh = self.windowHandle()
        if wh is None or getattr(self, "_host_window_wired", None) is wh:
            return
        self._host_window_wired = wh
        wh.screenChanged.connect(self._on_host_screen_changed)
        try:
            if hasattr(wh, "devicePixelRatioChanged"):
                wh.devicePixelRatioChanged.connect(self._on_screen_dpi_changed)
        except Exception:
            pass

    def _wire_dpi_screens(self, screens):
        # PySide6 6.9 does not expose QScreen.devicePixelRatioChanged — the
        # DPI re-perception after a Windows scaling change is picked up via
        # the dots-per-inch signals (guarded per binding version).
        for s in screens:
            if id(s) in self._wired_screen_ids:
                continue
            try:
                # geometryChanged / availableGeometryChanged matter as much
                # as the DPI ones and were missing: the UI scale comes from
                # the work-area WIDTH (resolution_scale), so a monitor that
                # changes resolution in place — 1280x720 while a receiver
                # negotiates, then 4K — changes the scale without touching
                # DPI, and nothing here noticed. The window kept the size it
                # was given for the small mode while its contents were
                # re-laid out for the big one.
                for sig in ("logicalDotsPerInchChanged",
                            "physicalDotsPerInchChanged",
                            "physicalSizeChanged",
                            "virtualGeometryChanged",
                            "geometryChanged",
                            "availableGeometryChanged"):
                    if hasattr(s, sig):
                        getattr(s, sig).connect(self._on_screen_dpi_changed)
            except Exception:
                pass
            self._wired_screen_ids.add(id(s))

    def _on_screen_added(self, screen):
        logger.info(f"Screen added: wiring DPI signals for {screen.name()}")
        self._wire_dpi_screens([screen])
        self._schedule_panels_on_screen()

    def _on_screen_removed(self, screen):
        self._wired_screen_ids.discard(id(screen))
        self._schedule_panels_on_screen()

    def _on_screen_dpi_changed(self, _value=None):
        logger.info("DPI change detected via Qt screen signals")
        self._ui_scale_reapply_timer.start()
        self._schedule_panels_on_screen()

    def _schedule_panels_on_screen(self, *_args, follow: bool = False):
        """Once the monitors have stopped changing, put the open save-confirmation panels back where they can be
        seen. Debounced: a switch fires a burst of screen signals (eight in a row is ordinary).

        *follow*: the main window itself went to another screen, and the panels go with it. Any other signal (a
        resolution or scale change, a screen added or removed) only rescues a panel left on no screen at all - a
        panel the user put on another monitor stays there when a TV wakes up or a game changes display mode."""
        self._panels_follow_main = bool(getattr(self, "_panels_follow_main", False) or follow)
        timer = getattr(self, "_panels_on_screen_timer", None)
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.setInterval(900)
            timer.timeout.connect(self._keep_panels_on_screen)
            self._panels_on_screen_timer = timer
        timer.start()

    def _keep_panels_on_screen(self):
        """A panel opened before a monitor switch stayed on the old screen while the main window went to the one
        in front - found hours later, still open. It follows the main window; with the main window hidden (a game
        is running) it is only rescued when it sits on no screen at all. See keep_dialog_on_screen."""
        follow = bool(getattr(self, "_panels_follow_main", False))
        self._panels_follow_main = False
        try:
            from ui.dialogs.auto_scan_dialog import open_panels
            from ui.helpers import keep_dialog_on_screen
            for dlg in open_panels():
                if keep_dialog_on_screen(dlg, self, follow_anchor=follow):
                    logger.info("Save-confirmation panel moved after a monitor change (%s)",  # i18n-ignore (log text)
                                "with the main window" if follow else "it was on no screen")  # i18n-ignore (log text)
        except Exception:
            logger.debug("could not bring the open panels back on screen", exc_info=True)

    def _on_primary_screen_changed(self, screen=None):
        """The desktop's primary monitor changed under us.

        Treated exactly like the window moving to another screen: re-apply
        the scale, then re-fit the window once the monitors have stopped
        renegotiating. Both are debounced, so a card that flips primary two
        or three times while a receiver wakes up settles into one pass.
        """
        try:
            name = screen.name() if screen is not None else "?"
        except Exception:
            name = "?"
        logger.info("Primary screen changed to %s — re-applying UI scale", name)
        self._on_host_screen_changed(screen)

    def _on_host_screen_changed(self, _screen=None):
        logger.info(f"Screen changed signal received, triggering DPI reapply")
        self._ui_scale_reapply_timer.start()
        self._schedule_panels_on_screen(follow=True)
        # Windows can also shrink the window while monitors are settling
        # (a low-res TV plugged in and out). The saved size is still the
        # user's; re-apply it once the new screen is stable.
        QTimer.singleShot(600, self._refresh_window_geometry_after_screen)

    def _refresh_window_geometry_after_screen(self):
        """Re-apply the saved window size after a monitor change.

        The DPI reapply grows the window with the scale, but a monitor swap
        alone does not always trigger it (same scale, different resolution):
        the window would stay small until the user manually resizes. This
        restores the saved size — clamped to the new screen — and only ever
        GROWS the window, never shrinks a size the user set deliberately.
        """
        try:
            if self.windowState() & Qt.WindowState.WindowMaximized:
                return
            # A window in the tray is fitted when it comes back (setVisible);
            # growing it from here only added a size nothing had converted.
            if not self.isVisible():
                return
            # A scale re-apply that is still pending will resize the window by
            # the ratio itself; looking at the size before it has run compares
            # against a window the scale change has not reached yet.
            if self._ui_scale_reapply_timer.isActive():
                QTimer.singleShot(300, self._refresh_window_geometry_after_screen)
                return
            cfg = get_config()
            geo = cfg.get("window_geometry", None)
            if not isinstance(geo, dict):
                return
            w = max(900, int(geo.get("w", 1100)))
            h = max(600, int(geo.get("h", 720)))
            # The saved size belongs to the scale it was saved at. Used as it
            # stands on a screen with a different scale it made the window far
            # too big (or small) for its contents — convert it, the way
            # _restore_window_state does.
            try:
                from ui.helpers import ui_scale as _ui_scale
                saved_scale = float(geo.get("scale") or 0.0)
                now_scale = float(_ui_scale(self))
                if saved_scale > 0 and now_scale > 0 and abs(now_scale - saved_scale) > 0.02:
                    w = max(200, int(round(w * now_scale / saved_scale)))
                    h = max(200, int(round(h * now_scale / saved_scale)))
            except Exception:
                logger.debug("Could not convert the saved window size", exc_info=True)
            if self.width() >= w and self.height() >= h:
                return
            screen = self.screen() or QApplication.primaryScreen()
            if screen is not None:
                ag = screen.availableGeometry()
                w = min(w, max(640, int(ag.width() * 0.96)))
                h = min(h, max(480, int(ag.height() * 0.96)))
            self.resize(max(self.width(), w), max(self.height(), h))
        except Exception:
            pass
    
    def _reapply_ui_scale(self):
        """Refresh theme fonts + grow/shrink all windows when scale changed.

        Single coherent flow: window geometry → theme/fonts → page style
        cascade (via _on_theme_changed and _force_complete_refresh) →
        fixed-dimension recalc → settings slider sync. Each piece lives in
        exactly one place; earlier versions also refreshed pages, library
        cards (_load_library AND _rebuild_view), sidebar and overlay from
        here, restyling every widget 2-3 times per scale change."""
        from ui.helpers import (
            ui_scale, scale_all_top_level_windows,
            _recalculate_all_scaled_dimensions, _trace_scaled_state,
            clear_dialog_geometries,
        )
        from ui.styles.theme import get_theme_manager
        cur = ui_scale(self)
        prev = self._last_ui_scale
        if prev is not None and abs(cur - prev) < 0.02:
            return
        _trace_scaled_state(f"before {prev}->{cur}")
        self._last_ui_scale = cur
        logger.info(f"Applying UI scale change from {prev} to {cur}")
        scale_all_top_level_windows(prev if prev is not None else 1.0, cur)
        # Dialog footprints saved at the OLD scale would reopen stale-bigger
        # (or smaller) until manually resized — drop them for a fresh fit.
        # (Settings preview already clears them; this covers the live DPI path.)
        try:
            from core.config_manager import get_config
            if get_config().get("ui_scale_auto", True):
                clear_dialog_geometries()
        except Exception:
            pass
        theme = get_config().get("theme", "dark")
        get_theme_manager().apply(theme, QApplication.instance())
        self._on_theme_changed(theme)

        # Force complete refresh of all widgets
        self._force_complete_refresh()

        # Recalculate fixed-size chrome at the new scale
        try:
            _recalculate_all_scaled_dimensions()
        except Exception as e:
            logger.warning(f"Failed to recalculate scaled widgets: {e}")

        # Update settings page slider and percentage to reflect new scale
        if hasattr(self, "_settings_page") and self._settings_page is not None:
            try:
                current_scale = ui_scale(self)
                # Align controls AND the dirty snapshot so the automatic DPI
                # switch never looks like a user change.
                self._settings_page.sync_external_ui_scale(current_scale)
                logger.info(f"Updated settings page scale UI to {current_scale}")
            except Exception as e:
                logger.warning(f"Failed to update settings page scale UI: {e}")
        _trace_scaled_state(f"after {prev}->{cur}")
    
    def _force_complete_refresh(self):
        """Force complete refresh of all child widgets."""
        try:
            from ui.helpers import _refresh_child_widgets
            _refresh_child_widgets(self)
            logger.info("Forced complete refresh of all child widgets")
            
            # Force rebuild of problematic components
            self._rebuild_problematic_components()
        except Exception as e:
            logger.warning(f"Failed to force complete refresh: {e}")
    
    def _rebuild_problematic_components(self):
        """Rebuild components that don't scale properly with DPI changes."""
        try:
            # Rebuild sidebar navigation slots
            if hasattr(self, "_sidebar"):
                try:
                    self._sidebar.updateGeometry()
                    self._sidebar.update()
                    logger.info("Rebuilt sidebar")
                except Exception as e:
                    logger.warning(f"Failed to rebuild sidebar: {e}")
            
            # Rebuild overlay
            try:
                if hasattr(self, '_overlay') and self._overlay is not None:
                    # Its own stylesheet (when its monitor's scale is not the
                    # application's) is a copy of the one just rebuilt.
                    self._overlay.on_app_scale_changed()
                    self._overlay.updateGeometry()
                    self._overlay.update()
                    logger.info("Rebuilt overlay")
                else:
                    logger.info("No overlay instance found to rebuild")
            except Exception as e:
                logger.warning(f"Failed to rebuild overlay: {e}")
            
            # Force rebuild of game cards in library
            if hasattr(self, "_library_page") and self._library_page is not None:
                try:
                    self._library_page._rebuild_view()
                    logger.info("Rebuilt library cards")
                except Exception as e:
                    logger.warning(f"Failed to rebuild library cards: {e}")
            
            # Force rebuild of sync page components
            if hasattr(self, "_sync_page") and self._sync_page is not None:
                try:
                    self._sync_page.updateGeometry()
                    self._sync_page.update()
                    logger.info("Rebuilt sync page")
                except Exception as e:
                    logger.warning(f"Failed to rebuild sync page: {e}")
            
            # Force rebuild of backups page components
            if hasattr(self, "_backups_page") and self._backups_page is not None:
                try:
                    self._backups_page.updateGeometry()
                    self._backups_page.update()
                    logger.info("Rebuilt backups page")
                except Exception as e:
                    logger.warning(f"Failed to rebuild backups page: {e}")
            
            # Force rebuild of overview page components
            if hasattr(self, "_overview_page") and self._overview_page is not None:
                try:
                    self._overview_page.updateGeometry()
                    self._overview_page.update()
                    logger.info("Rebuilt overview page")
                except Exception as e:
                    logger.warning(f"Failed to rebuild overview page: {e}")
                    
        except Exception as e:
            logger.warning(f"Failed to rebuild problematic components: {e}")

    def _migrate_manual_path_stubs(self):
        try:
            n = get_library().migrate_manual_path_stubs()
            if n:
                try:
                    self._backups_page._load_games()
                    self._backups_page._refresh_list()
                except Exception:
                    pass
                try:
                    self._library_page._load_library()
                except Exception:
                    pass
        except Exception:
            logger.exception("Manual-path stub migration failed")

    def _style_credits_btn(self):
        """Theme-owned via #credits_nav_btn — kept as a hook for theme refresh."""
        self._credits_btn.setObjectName("credits_nav_btn")

    def _show_credits(self):
        from ui.dialogs.credits_dialog import CreditsDialog
        CreditsDialog(self).exec()

    def _p2p_service(self):
        """The receive session lives here, not in its panel, so it survives
        the panel being closed (see ui.p2p_receive_service)."""
        svc = getattr(self, "_p2p_receive_svc", None)
        if svc is None:
            from ui.p2p_receive_service import P2pReceiveService
            svc = P2pReceiveService(self)
            svc.offer_arrived.connect(self._on_p2p_offer_arrived)
            svc.friends = self._p2p_friends_service()   # to hand the token to a friend
            # What becomes of a chat attachment the person accepted (it is taken
            # in here; the card in the Friends panel follows it).
            svc.attachment_event.connect(svc.friends.on_attachment_event)
            self._p2p_receive_svc = svc
            self._p2p_panel_open = False
            # A download goes on with the panel closed: the sidebar shows it (and only
            # its overall percentage); clicking the entry opens the same page again.
            svc.changed.connect(self._refresh_p2p_receive_shelf)
        return svc

    def _open_p2p_receive_dialog(self):
        if getattr(self, "_p2p_panel_open", False):
            return
        from ui.dialogs.p2p_receive_dialog import P2pReceiveDialog
        svc = self._p2p_service()
        self._p2p_panel_open = True
        self._refresh_p2p_receive_shelf()           # (it is on screen: not in the sidebar)
        try:
            P2pReceiveDialog(svc, self).exec()
        finally:
            self._p2p_panel_open = False
            self._refresh_p2p_receive_shelf()

    def _bring_up_for_overlay_button(self) -> bool:
        """A notification's button wants the application window. Over a game in exclusive fullscreen it comes up the way Open App
        brings it (frameless, in the higher band, over the dimmed backdrop) - shown as an ordinary window and given the foreground it
        takes the game to the desktop. True when the overlay is such a window: the app is up that way (or already was), and the caller
        must not show, raise or activate it again."""
        try:
            ov = self._overlay
            if platform.system() == "Windows" and ov is not None and getattr(ov, "_rw_exclusive", False):
                if not self._is_modal_mode:
                    self._show_modal_app(from_user_action=True)
                return True
        except Exception:
            logger.debug("could not open the app over the game for a notification's button", exc_info=True)
        return False

    def _open_p2p_receive_with_window(self):
        """Open the page on the person's say-so (a notification's button): the window comes
        up if it was away, since they asked for it."""
        if not self._bring_up_for_overlay_button():
            if self.isMinimized():
                self.showNormal()
            elif not self.isVisible():
                self.show()
            self.raise_()
            self.activateWindow()
        self._open_p2p_receive_dialog()

    def _refresh_p2p_receive_shelf(self):
        """One sidebar entry for the download that is under way (or over with files that can
        still be asked for) while the panel is closed; none otherwise."""
        svc = getattr(self, "_p2p_receive_svc", None)
        if svc is None:
            return
        shelf = getattr(self, "_p2p_receive_shelf", None)
        if shelf is None:
            from ui.p2p_receive_shelf import P2pReceiveShelf
            shelf = self._p2p_receive_shelf = P2pReceiveShelf(svc)
        entry = self._shelved_entry_for(shelf)
        show = shelf.wanted() and not getattr(self, "_p2p_panel_open", False)
        if not show:
            if entry is not None:
                self._drop_shelf_entry(entry)
                self._shelved_add_entries = [e for e in self._shelved_add_entries if e is not entry]
                self._shelved_adds_host.setVisible(bool(self._shelved_add_entries))
            return
        try:
            if entry is None:
                btn = NavButton(shelf.shelve_nav_label(), "📥")
                btn.clicked.connect(lambda _=False: self._open_p2p_receive_dialog())
                self._shelved_adds_layout.addWidget(btn)
                entry = {"dlg": shelf, "btn": btn, "kind": "p2p_receive"}
                self._shelved_add_entries.append(entry)
                self._attach_shelf_cancel(entry, shelf)
                self._shelved_adds_host.setVisible(True)
            btn = entry["btn"]
            # (blinking while it is moving - or while it waits for the person's yes or no)
            btn.set_status("running" if shelf.shelve_working() or shelf.shelve_attention() else "done")
            btn.update_label(shelf.shelve_nav_label())
            btn.setToolTip(shelf.shelve_nav_tooltip())
            done, total, _name = shelf.shelve_progress()
            btn.set_progress(done, total)
            self._tick_shelf_cancel(entry, shelf.has_shelvable_work())
        except RuntimeError:
            pass

    # ── Sending by hand ──────────────────────────────────────────────────
    #
    # The send window is not modal for good: ✕ puts it away in the sidebar (one
    # entry each, with its own progress and Cancel) and the transfer goes on
    # while the person gets on with other things. It follows the pattern of the
    # other put-away windows (see _on_manual_path_shelved).

    def _open_p2p_send_dialog(self, entry=None, **kwargs):
        """Open the send window for *entry* (a backup), or for hand-picked files
        (``files``, ``label``, ``folder_name``, ``token``, ``auto_start``: see
        P2pSendDialog). Returns it."""
        from ui.dialogs.p2p_send_dialog import P2pSendDialog
        dlg = P2pSendDialog(entry, self, **kwargs)
        dlg.shelved.connect(lambda d=dlg: self._on_p2p_send_shelved(d))
        dlg.shelve_status.connect(lambda d=dlg: self._refresh_p2p_send_shelf(d))
        dlg.finished.connect(lambda _r, d=dlg: self._on_p2p_send_finished(d))
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()
        return dlg

    def _refresh_p2p_send_shelf(self, dlg):
        entry = self._shelved_entry_for(dlg)
        if entry is None or entry.get("btn") is None:
            return                      # (still on screen: nothing to keep up to date)
        try:
            # (a send that is waiting for the other PC to ask for more is not "running")
            working = getattr(dlg, "shelve_working", dlg.has_shelvable_work)()
            btn = entry["btn"]
            btn.set_status("running" if working else "done")
            btn.update_label(dlg.shelve_nav_label())
            btn.setToolTip(dlg.shelve_nav_tooltip())
            done, total, _name = dlg.shelve_progress()
            btn.set_progress(done, total)
            # (the way to end it stays while it only waits for the other PC to ask for more)
            self._tick_shelf_cancel(entry, dlg.has_shelvable_work())
        except RuntimeError:
            pass

    def _on_p2p_send_shelved(self, dlg):
        if self._shelved_entry_for(dlg) is None:
            btn = NavButton(t("p2p.send_shelved_nav"), "📤")
            btn.clicked.connect(lambda _=False, d=dlg: d.unshelve())
            self._shelved_adds_layout.addWidget(btn)
            entry = {"dlg": dlg, "btn": btn, "kind": "p2p_send"}
            self._shelved_add_entries.append(entry)
            self._attach_shelf_cancel(entry, dlg)
            self._shelved_adds_host.setVisible(True)
        self._refresh_p2p_send_shelf(dlg)
        QTimer.singleShot(0, lambda d=dlg: self._clear_phantom_add_game_modal(d))

    def _on_p2p_send_finished(self, dlg):
        keep = []
        for e in self._shelved_add_entries:
            if e.get("dlg") is dlg:
                self._drop_shelf_entry(e)
            else:
                keep.append(e)
        self._shelved_add_entries = keep
        self._shelved_adds_host.setVisible(bool(keep))
        dlg.deleteLater()

    # ── Friends ──────────────────────────────────────────────────────────

    def _setup_p2p_friends(self):
        """Friends are looked after from a few seconds after start, so the
        tokens they send arrive while the person plays (see
        ui.p2p_friends_service for when the network is really up)."""
        QTimer.singleShot(8000, self._start_p2p_friends)

    def _p2p_friends_service(self):
        svc = getattr(self, "_p2p_friends_svc", None)
        if svc is None:
            from ui.p2p_friends_service import P2pFriendsService, set_friends_service
            svc = P2pFriendsService(self)
            svc.message_received.connect(self._on_friend_message)
            svc.group_message.connect(self._on_group_message)
            svc.group_invite.connect(self._on_group_invite)
            svc.group_kicked.connect(self._on_group_kicked)
            svc.changed.connect(self._update_friends_button)
            svc.lock_changed.connect(lambda _locked: self._update_friends_button())
            svc.receiver_fn = self._p2p_service         # takes an accepted attachment in
            self._p2p_friends_svc = svc
            self._p2p_friends_panel = None
            set_friends_service(svc)
        return svc

    def _start_p2p_friends(self):
        try:
            svc = self._p2p_friends_service()
            if svc.store.friends:       # nobody to listen for yet: stay quiet
                svc.start()
        except Exception as e:
            logger.debug(f"P2P friends start failed: {e}")

    def _open_p2p_friends_panel(self, friend_id: str = "", *, toggle: bool = True, group_id: str = "",
                                bring_up: bool = False):
        """Slide the friend list out of the sidebar - or, with *friend_id* (*group_id*), straight
        onto that friend's (group's) chat (the notification's button). The sidebar's button
        toggles it; *toggle* False only ever opens it. Brings the window up first:
        the person may be reading it from the tray."""
        svc = self._p2p_friends_service()
        panel = getattr(self, "_p2p_friends_panel", None)
        if friend_id or group_id or bring_up:
            # (also when the panel is already up: it may be behind other windows, or
            # the window put away, and the chat switching there would look like nothing)
            if not self._bring_up_for_overlay_button():
                if self.isMinimized():
                    self.showNormal()
                elif not self.isVisible():
                    self.show()
                self.raise_()
                self.activateWindow()
        if panel is not None:
            if panel.closing:
                # On its way out: a click on the button is ignored, a request to open
                # (a notification's, "Manage friends") is asked again once it has gone.
                if friend_id or group_id or bring_up or not toggle:
                    QTimer.singleShot(250, lambda: self._open_p2p_friends_panel(
                        friend_id, toggle=False, group_id=group_id, bring_up=bring_up))
                return
            if friend_id:
                panel.show_friend(friend_id)
            elif group_id:
                panel.show_group(group_id)
            elif toggle and not bring_up:
                panel.close_panel()
            return
        from ui.dialogs.p2p_friends_dialog import P2pFriendsPanel
        panel = P2pFriendsPanel(svc, self.centralWidget(), self._sidebar, open_friend=friend_id,
                                open_group=group_id)
        panel.closed.connect(self._on_p2p_friends_panel_closed)
        self._p2p_friends_panel = panel
        panel.open_panel()

    def _on_p2p_friends_panel_closed(self):
        self._p2p_friends_panel = None
        self._update_friends_button()

    def _on_friend_message(self, friend_id: str, message_id: str):
        """A friend's message arrived and is worth telling the person about (the
        service has already left out a locked list and a conversation that is
        open): a notification like any other, with a button that opens it."""
        svc = self._p2p_friends_service()
        msg = svc.message(message_id)
        friend = svc.store.get(friend_id)
        overlay = getattr(self, "_overlay", None)
        if msg is not None and friend is not None and overlay is not None:
            try:
                overlay.show_friend_message(friend_id, friend.display, svc.preview(msg))
            except Exception as e:
                logger.debug(f"Friend message notification failed: {e}")
        self._update_friends_button()

    def _on_group_message(self, group_id: str, entry_id: str):
        """A message or an attachment offer arrived in a group and is worth telling the person about
        (the service has left out a locked list, a group they are looking at and a silenced one)."""
        svc = self._p2p_friends_service()
        info = svc.group_preview(group_id, entry_id)
        overlay = getattr(self, "_overlay", None)
        if info["group"] and overlay is not None:
            try:
                overlay.show_group_message(group_id, info["group"], info["sender"], info["text"])
            except Exception as e:
                logger.debug(f"Group message notification failed: {e}")
        self._update_friends_button()

    def _on_group_invite(self, group_id: str):
        svc = self._p2p_friends_service()
        rec = next((r for r in svc.group_invites() if r["gid"] == group_id), None)
        overlay = getattr(self, "_overlay", None)
        if rec is not None and overlay is not None:
            name = svc.member_label(rec["inviter"])
            try:
                overlay.show_group_invite(group_id, t("p2p.groups_notice_invite", name=name, group=rec["name"]))
            except Exception as e:
                logger.debug(f"Group invitation notification failed: {e}")

    def _on_group_kicked(self, group_id: str):
        svc = self._p2p_friends_service()
        g = svc.group(group_id)
        overlay = getattr(self, "_overlay", None)
        if g is not None and overlay is not None:
            try:
                overlay.show_group_kicked(group_id, t("p2p.groups_notice_kicked", group=g.name))
            except Exception as e:
                logger.debug(f"Group removal notification failed: {e}")
        self._update_friends_button()

    def _update_friends_button(self):
        """The badge on the sidebar button: how many different friends have
        something unread. Kept while the list is locked."""
        btn = getattr(self, "_p2p_friends_btn", None)
        if btn is None:
            return
        svc = getattr(self, "_p2p_friends_svc", None)
        people = svc.unread_friends() if svc is not None else 0
        total = svc.unread_total() if svc is not None else 0
        badge = getattr(self, "_p2p_friends_badge", None)
        if badge is not None:
            badge.set_count(people)
        tip = t("p2p.friends_button_tooltip")
        if people:
            tip += "\n" + t("p2p.friends_button_unread", count=people)
            if total > people:
                tip += "\n" + t("p2p.friends_button_unread_total", count=total)
        if svc is not None and svc.locked:
            tip += "\n" + t("p2p.friends_button_locked")      # (sealed: nobody is listening)
        btn.setToolTip(tip)

    def _on_p2p_offer_arrived(self):
        """A sender used the token while the panel was closed. The panel is NOT brought up:
        it would land in front of whatever the person is doing. It is already in the sidebar,
        and a notification says so, with a button that opens it (which takes it off the
        sidebar while it is open, and puts it back if it is closed without an answer)."""
        svc = self._p2p_service()
        if self._p2p_panel_open or svc.state != "offer":
            return
        self._refresh_p2p_receive_shelf()
        text = self._p2p_offer_text(svc.offer)
        overlay = getattr(self, "_overlay", None)
        if overlay is not None:
            try:
                overlay.show_p2p_offer(text)
                return
            except Exception as e:
                logger.debug(f"Offer notification failed: {e}")
        tray = getattr(self, "_tray", None)
        if tray is not None:
            try:
                tray.showMessage(t("p2p.receive_notice_title"), re.sub(r"<[^>]+>", "", text),
                                 tray.icon(), 8000)
            except Exception as e:
                logger.debug(f"Offer tray notice failed: {e}")

    @staticmethod
    def _p2p_offer_text(offer) -> str:
        """One line for the notification: who, and what is on offer."""
        import html
        from core import fmt_size
        if offer is None:
            return ""
        who = (offer.sender_username or "").strip()
        if offer.kind == "file":
            what = t("p2p.receive_notice_files", count=offer.count or 1, size=fmt_size(offer.size))
        else:
            what = t("p2p.receive_notice_save", game=offer.game_name or offer.filename)
        return (f"<b>{html.escape(who)}</b> — " if who else "") + html.escape(what)

    def _on_sync_batch_progress(self, done: int, total: int, name: str):
        if total <= 0:
            return
        if done == 0 and not self._sync_batch_notice.isVisible():
            self._sync_batch_notice.begin(t("batch.sync_label"), total, name or "")
            self._sync_batch_notice.set_cancel(
                t("common.cancel"), self._cancel_sync_batch, min_seconds=30)
        else:
            self._sync_batch_notice.update_progress(done, total, name or "")

    def _cancel_sync_batch(self):
        """Cancel the running sync batch: drain the queue and finish inflight."""
        from sync import get_orchestrator
        orch = get_orchestrator()
        if orch is not None:
            with orch._sync_lock:
                orch._sync_job_queue.clear()
            logger.info("Sync batch cancelled by user")
            if getattr(orch, "_sync_batch", None):
                orch._sync_batch["pending_ids"] = []

    def _on_sync_batch_finished(self, done: int, name: str = ""):
        if done == 1 and name:
            msg = t("batch.sync_done_one", name=name)
        else:
            msg = t("batch.sync_done", done=done)
        self._sync_batch_notice.finish(msg)
        # One aggregated toast at the end (plain append to the already-built
        # queue). Single-game sync toasts stay suppressed during the batch.
        try:
            if self._overlay:
                self._overlay.show_batch_done("sync", done, name if done == 1 else "")
        except Exception:
            logger.debug("batch toast after Sync Tutti failed", exc_info=True)
        self._update_sidebar_status()
        try:
            self._overview_page.refresh()
        except Exception:
            pass
        # The batch moved real data — the library cards' sync status, the
        # backups list (freshly downloaded zips) and the overview activity
        # would otherwise stay stale until the user happens to trigger a
        # rebuild ("Sync Tutti didn't update anything" report). Library
        # reload is chunked and only runs when the page is visible; the
        # backups list refreshes in place.
        try:
            self._library_page.wipe_and_reload()
        except Exception:
            pass
        try:
            self._backups_page._load_games()
            self._backups_page._refresh_list()
        except Exception:
            pass
        from ui.helpers import trim_process_memory
        QTimer.singleShot(400, trim_process_memory)

    def _resume_pending_batch_jobs(self):
        """Restart Backup/Sync Tutti / Aggiunta multipla left unfinished."""
        from core import pending_batch_jobs as _pbj
        from core.concurrency import backup_max_inflight, sync_max_inflight

        bak = _pbj.get_job(_pbj.KEY_BACKUP_ALL)
        if bak and bak.get("pending_ids"):
            ids = list(bak["pending_ids"])
            completed = list(bak.get("completed_ids") or [])
            logger.info(
                f"Resuming Backup Tutti: {len(ids)} remaining "
                f"({len(completed)} already done)")
            self._backup_max_inflight = backup_max_inflight()
            self._backup_batch = {
                "pending_ids": ids,
                "completed_ids": completed,
                "force": bool(bak.get("force")),
                "started_at": bak.get("started_at") or "",
                "source": bak.get("source") or "resume",
                "total": len(ids) + len(completed),
                # Genuinely NEW backups (dedup-skipped games must not inflate
                # the completion message: 21 checked ≠ 21 created).
                "created_ids": [],
                # A resumed batch was started by Backup Tutti, not by "sync
                # everything"; that chain does not survive a restart.
                "then_sync": False,
            }
            get_library().begin_bulk()
            _first_name = self._batch_item_name(ids[0])
            self._backup_batch_notice.begin(
                t("batch.backup_label"),
                self._backup_batch["total"], _first_name)
            self._backup_batch_notice.update_progress(
                len(completed), self._backup_batch["total"], _first_name)
            for gid in ids:
                self._enqueue_backup(
                    gid, force_full=bool(bak.get("force")),
                    silent=True, part_of_batch=True, check_unbacked=True)
            self._pump_backup_queue()

        syn = _pbj.get_job(_pbj.KEY_SYNC_ALL)
        if syn and syn.get("pending_ids"):
            orch = get_orchestrator()
            if orch.is_online():
                pending_set = set(syn["pending_ids"])
                jobs = [j for j in (syn.get("jobs") or [])
                        if j.get("game_id") in pending_set]
                if not jobs:
                    # Rebuild minimal jobs from library
                    for gid in syn["pending_ids"]:
                        e = get_library().get_by_id(gid)
                        if e and e.save_paths:
                            jobs.append({
                                "game_id": e.id,
                                "game_name": e.name,
                                "save_paths": list(e.save_paths),
                                "exe_path": e.exe_path or "",
                                "computed_folder_name": e.computed_folder_name or "",
                                "name_history": list(e.name_history or []),
                            })
                if jobs:
                    _done = list(syn.get("completed_ids") or [])
                    logger.info(
                        f"Resuming Sync Tutti: {len(jobs)} remaining "
                        f"({len(_done)} already done)")
                    orch._sync_max_inflight = sync_max_inflight()
                    # Hand the tally over, or the resume overwrites the
                    # persisted job with an empty completed list — see
                    # enqueue_sync_batch.
                    orch.enqueue_sync_batch(jobs, source="resume",
                                            prior_completed_ids=_done)
            else:
                logger.info("Pending Sync Tutti kept on disk — provider offline")

        man = _pbj.get_job(_pbj.KEY_MANUAL_BATCH)
        if man:
            self._show_manual_path_dialog(resume_state=man)

        sea = _pbj.get_job(_pbj.KEY_SEARCH_BATCH)
        if sea and sea.get("pending_ids"):
            pending = list(sea["pending_ids"])
            completed = list(sea.get("completed_ids") or [])
            logger.info(
                f"Resuming batch web search: {len(pending)} remaining "
                f"({len(completed)} already done)")
            self._start_batch_game_search(
                pending,
                prior_done=len(completed),
                prior_matched=int(sea.get("matched") or 0),
                prior_completed_ids=completed,
            )

    def _show_manual_path_dialog(self, resume_state: dict | None = None,
                                 dropped: list | None = None):
        """Open Aggiunta multipla with show() so ✕ can shelve to the sidebar.

        *dropped*: folders dropped on the Backups page — added to the window's
        list as single entries, whether it is new, already open, or put away
        in the sidebar."""
        from ui.dialogs.manual_path_dialog import ManualPathDialog
        existing = self._manual_path_dlg
        if existing is not None:
            try:
                existing.unshelve()
                if not dropped or existing.isVisible():
                    if dropped:
                        existing.add_dropped_paths(dropped)
                    return
                # It had finished while put away, and closed itself on
                # coming back: the drop opens a fresh one.
                self._manual_path_dlg = None
            except RuntimeError:
                self._manual_path_dlg = None
        dlg = ManualPathDialog(self)
        self._manual_path_dlg = dlg
        dlg.shelved.connect(lambda: self._on_manual_path_shelved(dlg))
        dlg.shelve_status.connect(lambda: self._refresh_manual_path_shelf(dlg))
        dlg.finished.connect(lambda _r: self._on_manual_path_finished(dlg))
        if resume_state:
            dlg.restore_persisted_state(resume_state)
        if dropped:
            dlg.add_dropped_paths(dropped)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _refresh_manual_path_shelf(self, dlg):
        for e in self._shelved_add_entries:
            if e.get("dlg") is not dlg:
                continue
            btn = e.get("btn")
            if btn is None:
                return
            try:
                btn.set_status("running" if dlg.has_shelvable_work() else "done")
                btn.update_label(dlg.shelve_nav_label())
                btn.setToolTip(dlg.shelve_nav_tooltip())
                done, total, _name = dlg.shelve_progress()
                btn.set_progress(done, total)
                self._tick_shelf_cancel(e, dlg.has_shelvable_work())
            except RuntimeError:
                pass
            return

    def _on_manual_path_shelved(self, dlg):
        entry = None
        for e in self._shelved_add_entries:
            if e.get("dlg") is dlg:
                entry = e
                break
        if entry is None:
            btn = NavButton(t("manual_path.shelved_nav"), "📁")
            btn.clicked.connect(lambda _=False, d=dlg: self._resurrect_manual_path(d))
            self._shelved_adds_layout.addWidget(btn)
            entry = {"dlg": dlg, "btn": btn, "kind": "manual_path"}
            self._shelved_add_entries.append(entry)
            self._attach_shelf_cancel(entry, dlg)
            self._shelved_adds_host.setVisible(True)
        self._refresh_manual_path_shelf(dlg)
        QTimer.singleShot(0, lambda d=dlg: self._clear_phantom_add_game_modal(d))

    def _resurrect_manual_path(self, dlg):
        try:
            dlg.unshelve()
        except RuntimeError:
            pass

    def _on_manual_path_finished(self, dlg):
        if getattr(dlg, "added_entries", None):
            try:
                self._backups_page._load_games()
                self._backups_page._refresh_list()
            except Exception:
                pass
            try:
                self._library_page.refresh_styles()
            except Exception:
                pass
        if self._manual_path_dlg is dlg:
            self._manual_path_dlg = None
        # Remove sidebar entry
        keep = []
        for e in self._shelved_add_entries:
            if e.get("dlg") is dlg:
                self._drop_shelf_entry(e)
            else:
                keep.append(e)
        self._shelved_add_entries = keep
        self._shelved_adds_host.setVisible(bool(keep))

    # ── Tray ──────────────────────────────────────────────────────────────────

    def _setup_tray(self):
        """Build the tray icon — when the desktop actually has a tray.

        Never asked before, because Windows always has one. Plenty of Linux
        desktops do not: GNOME dropped the tray years ago and needs an
        extension for it, and a bare Wayland compositor has none at all.
        There, QSystemTrayIcon.show() succeeds and puts nothing anywhere —
        and since closing the window hides it into that tray, the window
        could not be brought back and the app could not be quit except by
        killing the process. See closeEvent, which now asks the same
        question.
        """
        if not QSystemTrayIcon.isSystemTrayAvailable():
            self._tray = None
            logger.info("No system tray on this desktop — closing the "
                        "window asks whether to minimise or quit, and Ctrl+Q "
                        "quits (the tray menu is where Quit normally lives).")
            return

        icon = QApplication.instance().windowIcon()
        if icon.isNull():
            # Fallback: load from assets directly
            _icon_candidates = [
                Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parent.parent)) / "assets" / "icon.ico",
                Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parent.parent)) / "assets" / "icon.png",
            ]
            for _ic_path in _icon_candidates:
                if _ic_path.exists():
                    icon = QIcon(str(_ic_path))
                    break

        self._tray = QSystemTrayIcon(icon, self)
        self._tray.setToolTip(t("app.name"))

        tray_menu = QMenu()
        tray_menu.addAction(QAction(t("tray.open"), self, triggered=self.show_and_raise))
        tray_menu.addSeparator()
        tray_menu.addAction(QAction(t("tray.overview"),      self, triggered=lambda: (self.show_and_raise(), self._switch_page(0))))
        tray_menu.addAction(QAction(t("tray.library"),       self, triggered=lambda: (self.show_and_raise(), self._switch_page(1))))
        tray_menu.addAction(QAction(t("tray.backups"),       self, triggered=lambda: (self.show_and_raise(), self._switch_page(3))))
        tray_menu.addSeparator()
        tray_menu.addAction(QAction(t("tray.quit"), self, triggered=self._quit_app))

        self._tray.setContextMenu(tray_menu)
        self._tray.activated.connect(self._on_tray_activated)
        self._tray.show()

    def _on_tray_activated(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            # Cancel any pending single click timer
            self._tray_click_timer.stop()
            self.show_and_raise()
        elif reason == QSystemTrayIcon.ActivationReason.Trigger:
            # Start timer for single click detection
            self._tray_click_timer.start(250)  # 250ms delay for double click detection

    def _on_tray_single_click(self):
        # Single click action: show overlay
        if self._overlay:
            stats = self._overview_page.get_stats_for_overlay()
            self._overlay.show_manual(stats)

    def show_and_raise(self):
        """Show and bring to front from any state including minimised.

        Coming back from the tray after a game is exactly the case
        raise_/activateWindow does not cover on Windows: the foreground still
        belongs to the game that is closing (or to whatever was behind it), so
        the request is downgraded to a flashing taskbar button and SaveSync
        reappears UNDER whatever the user had open. force_foreground does the
        rest — transiently, without pinning the window above everything.
        """
        if hasattr(self, "_stage2_idle_threads_timer"):
            self._stage2_idle_threads_timer.stop()
        # _hidden_for_game is still True here for a manual reopen mid-session
        # (tray, hotkey, overlay) — the automatic restore-on-exit path clears
        # it BEFORE calling show_and_raise, so this only fires for the case
        # Stage 1/2 can't otherwise reach: brought up while a game is still
        # running.
        if getattr(self, "_hidden_for_game", False):
            self._reopened_mid_game = True
        if self.isMinimized():
            self.showNormal()
        elif not self.isVisible():
            self.show()
        from ui.helpers import force_foreground
        force_foreground(self)

    def _hide_to_tray_for_game(self):
        """Minimise SaveSync to the system tray when a game starts, so it stays
        out of the way during play. The counterpart _restore_from_tray_after_game
        brings it back on game exit. No-op if disabled, already hidden, or while
        the modal/blur app is showing."""
        if not get_config().get("hide_to_tray_on_game_launch", True):
            return
        if self._is_modal_mode or self._hidden_for_game or not self.isVisible():
            return
        try:
            self._save_window_state()
            if self._tray is not None:
                self.hide()
            else:
                # No tray to hide into: minimise instead, so the window is
                # still reachable from the taskbar or dock while the game
                # runs. Hiding it there would put SaveSync out of reach for
                # the whole session.
                self.showMinimized()
            self._hidden_for_game = True
            self._reopened_mid_game = False   # fresh episode — nothing reopened yet
        except RuntimeError:
            pass

    def _restore_from_tray_after_game(self, exiting_id: str = ""):
        """Bring SaveSync back from the tray once NO game is still playing — the
        counterpart to _hide_to_tray_for_game. Only restores what WE hid
        (_hidden_for_game), and stays hidden while another game is still
        running so overlapping sessions don't pop the window early."""
        if not self._hidden_for_game:
            return
        try:
            others = [g for g in get_monitor().currently_playing() if g.id != exiting_id]
            if others:
                return   # another game is still running — stay in the tray
        except Exception:
            pass
        self._hidden_for_game = False
        self._reopened_mid_game = False
        self.show_and_raise()

    def _install_quit_shortcut(self):
        """Ctrl+Q quits, whether or not there is a tray to quit from.

        The tray menu used to be the ONLY way out. On a desktop without a
        tray — GNOME by default, a bare compositor, a kiosk — that left no
        way to end the application at all once closing stopped meaning
        quit. A standard shortcut costs nothing on the systems that do have
        a tray and is the whole answer on the ones that do not.
        """
        try:
            from PySide6.QtGui import QKeySequence, QShortcut
            self._quit_shortcut = QShortcut(QKeySequence.StandardKey.Quit, self)
            self._quit_shortcut.setContext(
                Qt.ShortcutContext.ApplicationShortcut)
            self._quit_shortcut.activated.connect(self._quit_app)
        except Exception:
            logger.debug("Could not install the quit shortcut", exc_info=True)

    def _quit_app(self):
        """Full application exit (tray 'Quit'). Since Qt 6.3 quit() first
        CLOSES every top-level window and ABORTS the quit if one ignores
        its close event — which our minimize-to-tray closeEvent does, so a
        tray Quit with the window open just re-hid it to the tray. The
        flag makes that close pass accept unconditionally."""
        self._really_quit = True
        QApplication.quit()

    def changeEvent(self, event):
        super().changeEvent(event)
        etype = event.type()
        if etype == QEvent.Type.ActivationChange:
            if self.isActiveWindow():
                # The clock _is_unattended reads for its third test.
                import time as _time
                self._last_active_mono = _time.monotonic()
                # Actively in use again — Stage 2 shouldn't be counting
                # down while we're the active window.
                if hasattr(self, "_stage2_idle_threads_timer"):
                    self._stage2_idle_threads_timer.stop()
            else:
                # Lost focus — not necessarily minimized, could just be
                # visible but unfocused (alt-tabbed to something else).
                # Same "not on focus" signal Stage 3's _is_unattended
                # already treats as valid on its own, at Stage 2's own,
                # shorter 2-minute threshold — matching it exactly,
                # instead of requiring the stricter "minimized" event
                # _on_window_minimized_or_hidden alone used to require.
                if hasattr(self, "_stage2_idle_threads_timer"):
                    self._stage2_idle_threads_timer.start()
        if etype == QEvent.Type.WindowStateChange:
            if self.isMinimized():
                self._on_window_minimized_or_hidden()
            else:
                if hasattr(self, "_stage2_idle_threads_timer"):
                    self._stage2_idle_threads_timer.stop()
                if self.isVisible():
                    from ui import data_guard
                    data_guard.request("restored")

    def closeEvent(self, event):
        config = get_config()

        # Explicit quit in progress (tray Quit, or the no-tray branch
        # below): never divert this close into the tray.
        if getattr(self, '_really_quit', False):
            self._save_window_state()
            event.accept()
            return

        if self._is_modal_mode:
            self._hide_modal_app()
            event.ignore()
            return

        # Always persist window geometry before hiding or quitting
        self._save_window_state()

        if config.get("minimize_to_tray", True):
            if self._tray is not None:
                event.ignore()
                self.hide()
                self._on_window_minimized_or_hidden()
            else:
                choice = self._ask_close_or_minimize()
                if choice == "cancel":
                    event.ignore()
                    return
                if choice == "quit":
                    event.accept()
                    self._really_quit = True
                    QApplication.quit()
                    return
                event.ignore()
                # showNormal FIRST, and that is not redundant. A window
                # restored by the window manager rather than by us can leave
                # Qt still believing it is minimised — it never saw the
                # transition — and showMinimized() on a state Qt already
                # holds is a no-op. That is why the second press of the
                # close button did nothing at all: the first minimised,
                # the manager restored, and Qt's idea of the state never
                # came back. Clearing it first guarantees a transition.
                if self.windowState() & Qt.WindowState.WindowMinimized:
                    self.showNormal()
                self.showMinimized()
                self._on_window_minimized_or_hidden()
        else:
            event.accept()
            # Mark before quit(): its own close-all-windows pass re-enters
            # closeEvent, which must keep accepting.
            self._really_quit = True
            QApplication.quit()

    def _ask_close_or_minimize(self) -> str:
        """Ask what the close button should mean when there is no tray.

        "Closing minimises instead of quitting" is a kindness as long as
        there is a tray to minimise TO: the icon is right there, one click
        brings the window back, and Quit is in its menu. Without a tray the
        same rule becomes a trap — the window goes to the taskbar, comes
        back, goes again, and no amount of pressing the close button ever
        ends the application. The only way out is a keyboard shortcut
        nobody has been told about.

        So where the setting cannot be honoured as written, the choice goes
        back to the person making it, every time, rather than being decided
        for them. Turning minimize-to-tray OFF still closes immediately and
        silently: someone who has said "closing means quitting" is not
        asked to confirm it twice.

        Returns "minimize", "quit" or "cancel".
        """
        if getattr(self, "_close_prompt_open", False):
            return "cancel"
        from PySide6.QtWidgets import QMessageBox
        self._close_prompt_open = True
        try:
            box = QMessageBox(self)
            box.setWindowModality(Qt.WindowModality.WindowModal)
            box.setIcon(QMessageBox.Icon.Question)
            box.setWindowTitle(t("main.no_tray_title"))
            box.setText(t("main.no_tray_body"))
            keep = box.addButton(t("common.minimize"),
                                 QMessageBox.ButtonRole.AcceptRole)
            leave = box.addButton(t("main.no_tray_quit"),
                                  QMessageBox.ButtonRole.DestructiveRole)
            stay = box.addButton(t("common.cancel"),
                                 QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(keep)
            box.setEscapeButton(stay)
            # Qt puts a message box where the window manager likes, which on
            # a large desktop is nowhere in particular. Centre it on the
            # screen the window is on — the same place the window itself
            # opens, so the question appears where the eye already is.
            #
            # show(), hide(), place, exec — and each of those four is load
            # bearing.
            #
            # A QMessageBox will not say how big it is until it is shown:
            # it recomputes the whole layout in showEvent. Measured here,
            # sizeHint said 889x167 and the box that appeared was 500x223,
            # so anything centred on the hint is centred on a fiction.
            #
            # And the position has to be the one it is FIRST MAPPED at. A
            # move afterwards is a request the window manager answers as it
            # sees fit — a Wayland compositor's X bridge answers it by
            # sliding the window inside a frame it added, moving the
            # contents rather than the window.
            #
            # show() runs showEvent synchronously, so the size is settled;
            # hide() before the event loop turns means the window is never
            # actually mapped, so there is no flash to see; exec() then maps
            # it once, where it was put.
            try:
                box.show()
                box.hide()
                screen = self.screen() or QApplication.primaryScreen()
                if screen is not None:
                    frame = box.frameGeometry()
                    frame.moveCenter(screen.availableGeometry().center())
                    box.move(frame.topLeft())
            except Exception:
                logger.debug("Could not centre the close prompt", exc_info=True)
            box.exec()
            clicked = box.clickedButton()
            if clicked is leave:
                return "quit"
            if clicked is stay:
                return "cancel"
            return "minimize"
        except Exception:
            # Whatever went wrong, do the reversible thing.
            logger.debug("Could not ask about closing", exc_info=True)
            return "minimize"
        finally:
            self._close_prompt_open = False

    def _save_window_state(self):
        """Persist current window geometry and maximised state to config.

        Uses config.save() (immediate flush) instead of the debounced set(),
        so the data reaches disk before the process exits.
        """
        config = get_config()
        is_max = bool(self.windowState() & Qt.WindowState.WindowMaximized)
        config.set("window_maximized", is_max)
        # x and y are still recorded, and nothing reads them any more: the
        # window opens centred (see _restore_window_state). They are kept
        # because they cost a line, they say where the window was when the
        # config was written, and dropping the keys would change the shape
        # of a validated setting for no gain.

        # normalGeometry() returns the pre-maximise size even when maximised,
        # so we can always store it without an oversized window on next launch.
        try:
            geo = self.normalGeometry()
        except Exception:
            geo = self.geometry()

        # The scale the size was written AT. Without it the number is
        # meaningless on any other screen: every font, padding and control
        # inside the window is multiplied by ui_scale, so a window saved at
        # 0.85 and reopened at 1.5 holds contents half again as big as the
        # frame it was sized for. scale_all_top_level_windows already does
        # this correction for a scale change while running; restoring from
        # disk is the same change, spread over a restart.
        try:
            from ui.helpers import ui_scale as _ui_scale
            # The scale the SIZE belongs to, which is not the scale now in
            # force when the window has been hidden through a monitor change.
            _scale = round(float(getattr(self, "_geometry_scale", None)
                                 or _ui_scale(self)), 4)
        except Exception:
            _scale = 0.0
        config.set("window_geometry", {
            "x": geo.x(), "y": geo.y(),
            "w": geo.width(), "h": geo.height(),
            "scale": _scale,
        })
        # Force immediate disk write — debounced write timer may not fire before exit
        config.save()

    def _restore_window_state(self):
        """Restore the saved window SIZE, centred on the screen.

        Size, maximised state and UI scale come back from config; the
        position does not — the window is centred every time it opens. See
        the centring block below for why.

        Also performs emergency safety check: if the saved size is unusable
        (larger than the work area) it is clamped, per dimension.
        """
        config = get_config()
        geo = config.get("window_geometry", None)
        if geo and isinstance(geo, dict):
            try:
                from PySide6.QtWidgets import QApplication as _QApp
                screen = _QApp.primaryScreen()
                available = screen.availableGeometry() if screen else None
                # Only floor absurd values (corrupt config) — do NOT inflate a
                # legitimately saved size: max(900, w) would trip the emergency
                # reset below on small screens (e.g. a real 800x600 window).
                x = int(geo.get("x", 100))
                y = int(geo.get("y", 100))
                w = max(200, int(geo.get("w", 1100)))
                h = max(200, int(geo.get("h", 720)))

                # Bring the saved SIZE to the scale in force now. The
                # position is not restored at all — the window is centred
                # below.
                try:
                    from ui.helpers import ui_scale as _ui_scale
                    saved_scale = float(geo.get("scale") or 0.0)
                    now_scale = float(_ui_scale(self))
                    if saved_scale > 0 and now_scale > 0 and abs(
                            now_scale - saved_scale) > 0.02:
                        factor = now_scale / saved_scale
                        w = max(200, int(round(w * factor)))
                        h = max(200, int(round(h * factor)))
                        logger.info(
                            "Window size rescaled %.2f->%.2f (x%.3f) -> %dx%d",
                            saved_scale, now_scale, factor, w, h)
                except Exception:
                    logger.debug("Could not rescale the saved window size",
                                 exc_info=True)

                # Emergency safety check: does the saved window still FIT?
                if available:
                    screen_w = available.width()
                    screen_h = available.height()
                    # "Beyond the limits" means it does not fit — not that it
                    # is merely large. The test used to be 90% of the work
                    # area in either dimension, which fires on windows that
                    # fit perfectly well: a 768x1026 window on a 1920x1080
                    # desktop is 95% of the height and entirely usable, and
                    # it was reset on every launch.
                    if w > screen_w or h > screen_h:
                        logger.warning(
                            f"Emergency: saved window size ({w}x{h}) does not fit "
                            f"the work area ({screen_w}x{screen_h}). Clamping."
                        )
                        # Clamp each dimension to what the screen allows,
                        # rather than substituting a default shape. The old
                        # code replaced the geometry with 1100x720, so a
                        # deliberately tall narrow window came back wide and
                        # short with nothing to undo it — the size the user
                        # had chosen was simply gone. Clamping keeps it
                        # recognisably theirs, and only in the dimension that
                        # actually overflowed.
                        #
                        # This does NOT touch auto-scale: the saved geometry
                        # can overflow for a benign reason (a monitor swap
                        # since the last run), and silently turning the
                        # user's auto-scale off on such a boot is what
                        # produced the "auto scale randomly disabled"
                        # reports.
                        w = min(w, screen_w)
                        h = min(h, screen_h)

                        # Show emergency toast after window is shown
                        from PySide6.QtCore import QTimer
                        QTimer.singleShot(100, self._show_dpi_emergency_toast)

                    # The window opens in the middle of the screen, at
                    # whatever size was saved. A remembered POSITION is worth
                    # less than it looks: the desk it was saved on may have
                    # had another monitor, the resolution may have changed,
                    # and a compositor that places windows itself ignores the
                    # request anyway — so the same config produced a window
                    # in a different place on every machine. The centre is
                    # somewhere the window is always fully on screen and
                    # always where it was last time.
                    x = available.x() + max(0, (available.width() - w) // 2)
                    y = available.y() + max(0, (available.height() - h) // 2)

                self.setGeometry(x, y, w, h)
            except Exception:
                pass
        if config.get("window_maximized", False):
            self.showMaximized()

    def _ensure_cheats_page(self):
        """Create the Cheats page on first use (replaces the stack placeholder)."""
        if self._cheats_page is not None:
            return self._cheats_page
        from ui.pages.cheats_page import CheatsPage
        page = CheatsPage()
        page.set_load_notice(self._cheats_load_notice)
        old = self._stack.widget(5)
        self._stack.removeWidget(old)
        old.deleteLater()
        self._stack.insertWidget(5, page)
        self._cheats_page = page
        return page

    def _reopen_shelved_load(self):
        """Sidebar notice clicked: back to the Cheats page, restore progress or open loaded editor."""
        page = self._ensure_cheats_page()
        self._switch_page(5)
        page.on_sidebar_notice_clicked()


    def _show_dpi_emergency_toast(self):
        """Show emergency DPI reset toast notification."""
        try:
            from PySide6.QtWidgets import QLabel, QWidget
            from PySide6.QtCore import Qt, QTimer
            from ui.styles.theme import palette
            from i18n import t
            from ui.helpers import scaled
            
            # Create toast widget
            toast = QWidget()
            toast.setObjectName("dpi_emergency_toast")
            
            # Use scaled dimensions for styling
            pad = scaled(12, self)
            border_radius = scaled(8, self)
            toast.setStyleSheet(f"""
                #dpi_emergency_toast {{
                    background: {palette('bg_card')};
                    border: 1px solid {palette('warning')};
                    border-radius: {border_radius}px;
                    padding: {pad}px;
                }}
            """)
            
            layout = QVBoxLayout(toast)
            layout.setContentsMargins(scaled(16, self), scaled(12, self), scaled(16, self), scaled(12, self))
            layout.setSpacing(scaled(4, self))
            
            title = QLabel(t("dpi.emergency_title"))
            title.setStyleSheet(f"color: {palette('warning')}; font-weight: bold; font-size: {scaled(13, self)}px;")
            layout.addWidget(title)
            
            msg = QLabel(t("dpi.emergency_message_auto"))
            msg.setStyleSheet(f"color: {palette('text')}; font-size: {scaled(11, self)}px;")
            msg.setWordWrap(True)
            layout.addWidget(msg)
            
            # Position toast at top center of main window with scaled dimensions
            geo = self.geometry()
            toast_w = min(scaled(400, self), geo.width() - scaled(40, self))
            toast_h = toast.sizeHint().height()
            x = geo.x() + (geo.width() - toast_w) // 2
            y = geo.y() + scaled(20, self)
            toast.setGeometry(x, y, toast_w, toast_h + scaled(40, self))
            toast.setParent(self)
            toast.setWindowFlags(Qt.WindowType.ToolTip | Qt.WindowType.FramelessWindowHint)
            toast.show()
            
            # Auto-hide after 5 seconds
            QTimer.singleShot(5000, toast.hide)
        except Exception:
            pass

    def _open_cheats_for(self, game_id: str):
        """The library's "Cheats" entry: open the editor already on that
        game, so the search step is skipped."""
        if self._ensure_cheats_page().open_for_game(game_id):
            self._switch_page(5)

    def _switch_page(self, idx: int):
        # If leaving previous page, invoke on_page_leave hook to cancel workers/pumps
        if self._active_nav_idx is not None and self._active_nav_idx != idx:
            old_page = self._stack.widget(self._active_nav_idx)
            if old_page is not None and hasattr(old_page, 'on_page_leave') and callable(old_page.on_page_leave):
                try:
                    old_page.on_page_leave()
                except Exception:
                    logger.debug("on_page_leave failed", exc_info=True)
        if idx == 5:
            self._ensure_cheats_page()
        for i, btn in enumerate(self._nav_buttons):
            btn.set_active(i == idx)
        self._stack.setCurrentIndex(idx)
        self._active_nav_idx = idx
        # A theme switch that happened while this page was hidden left its
        # inline, palette-dependent styles on the old palette — apply them now,
        # before it is painted.
        page = self._stack.widget(idx)
        if getattr(page, "_styles_stale", False):
            self._refresh_page_styles(page)
        # Overview / Library / Backups / Sync load after the page paints.
        if idx == 0:
            if hasattr(self, '_overview_page') and self._overview_page:
                self._overview_page.refresh_on_enter()
        elif idx == 1:
            self._library_page.on_page_enter()
        elif idx == 2:
            self._sync_page.ensure_loaded()
        elif idx == 3:
            self._backups_page.ensure_loaded()
        elif idx == 4:
            if hasattr(self._settings_page, 'ensure_loaded'):
                self._settings_page.ensure_loaded()
            if hasattr(self._settings_page, '_load_suppression_list'):
                self._settings_page._load_suppression_list()
        elif idx == 5:
            self._cheats_page.on_page_enter()

    def _on_refresh_all_pages(self):
        """Overview refresh button: wipe every open page so the next visit
        re-runs its async chunk pump (fresh reveal, fresh data)."""
        try:
            if get_monitor().currently_playing():
                return  # in-game: wiping pages would fight live file writes
        except Exception:
            pass
        for page in (self._library_page, self._sync_page, self._backups_page,
                     self._settings_page):
            wipe = getattr(page, "wipe_and_reload", None)
            if callable(wipe):
                try:
                    wipe()
                except Exception:
                    logger.debug(
                        f"wipe_and_reload failed for {type(page).__name__}",
                        exc_info=True)
        if self._cheats_page is not None:
            try:
                self._cheats_page.wipe_and_reload()
            except Exception:
                logger.debug("wipe_and_reload failed for CheatsPage",
                             exc_info=True)
        # No trim here. This runs inside the overview button's emit(), which
        # trims once when the whole refresh is done — trimming mid-wipe just
        # purged caches the remaining pages were about to rebuild from.

    # ── Overlay ───────────────────────────────────────────────────────────────

    def _setup_overlay(self):
        self._overlay = OverlayWidget()
        self._overlay.action_requested.connect(self._on_overlay_action)
        self._overlay.dont_show_again.connect(self._on_suppress_overlay)
        self._overlay.exclusive_blocked.connect(self._on_overlay_blocked_by_fullscreen)
        self._overlay.unknown_trashed.connect(self._on_unknown_trash)
        self._overlay.path_changed_expired.connect(self._on_path_changed_expired)
        self._overlay.friend_silenced.connect(
            lambda fid: self._p2p_friends_service().set_silenced(fid, True))
        self._overlay.group_silenced.connect(
            lambda gid: self._p2p_friends_service().set_group_silenced(gid, True))

    def _on_overlay_blocked_by_fullscreen(self, title: str, message: str):
        """Overlay could not show - not even as the picture over the game
        (OverlayWidget._present_over_exclusive) - because a game is in
        exclusive fullscreen: a game on the deny-list, the setting off, the
        window API refused.

        In exclusive fullscreen no window can appear without destroying the
        game's display mode, so nothing is shown - and nothing is played.
        This used to sound the Windows "asterisk" chime, once per skipped
        notification: automatic ones too ("Backup created"), so a session
        produced a ding for every backup and, on a burst, seven in six
        seconds - which reads as an error, not as a notification. It was
        also Windows-only. The slot stays connected: it is where any other
        channel for these notifications belongs.
        """
        logger.debug("Overlay skipped in exclusive fullscreen: %s", title)

    def _setup_blur_modal(self):
        """Setup the blur modal background widget."""
        self._blur_modal = BlurModalWidget()
        self._blur_modal.background_clicked.connect(self._on_blur_background_clicked)
        
        # Track focus changes to handle modal behavior
        QApplication.instance().focusObjectChanged.connect(self._on_focus_changed)

    def _show_tracking_toast_if_playing(self, game_id: str, delay_ms: int = 350):
        """Show the deferred "now tracking" toast for a game whose cloud
        prompt has just been resolved.

        When a cloud prompt is going to be shown at launch, the plain
        tracking toast is skipped (show_toast=False in
        _start_tracking_after_cloud_check) to avoid racing the same overlay
        widget — the prompt's resolution must therefore hand over to the
        toast (parent → child notification order), otherwise the session is
        tracked without ever being communicated. Called by every resolution
        path of the cloud prompts; no-op if the game already exited.
        """
        entry = get_library().get_by_id(game_id)
        if not entry or not self._overlay:
            return
        if not get_config().get("show_overlay_on_launch", True):
            return
        playing_ids = {g.id for g in get_monitor().currently_playing()}
        if entry.id not in playing_ids:
            return
        from core.engines.game_engine import engine_display, engine_for_game
        eng = engine_display(engine_for_game(entry))
        QTimer.singleShot(
            delay_ms, lambda n=entry.name, e=entry.exe_path, eng=eng:
                self._overlay.show_game_launched(n, e, eng))


    def _on_overlay_action(self, action: str, context: str):
        # The overlay buttons that start (or answer for) a backup or a restore
        # leave a line: a backup that appears right after a launch prompt could
        # otherwise not be told apart from an automatic one.
        if action in ("backup_now_unbacked", "backup_current", "backup_all",
                      "restore_newest", "force_restore"):
            logger.info(f"Overlay action chosen: {action}")
        # Matched FIRST: this context is "procname|game_id", not an exe path,
        # so it must never fall through to a branch that treats it as one.
        if action in ("confirm_process_match", "reject_process_match"):
            proc_name, _, game_id = context.partition("|")
            self._pending_unverified.pop((proc_name, game_id), None)   # answered
            get_monitor().confirm_unverified_match(
                proc_name, game_id, accept=(action == "confirm_process_match"))
            return
        # Same shape ("game_id|backup_id"), so it is matched before anything
        # that would read the context as an executable path.
        if action in ("restore_newest", "force_restore"):
            game_id, _, backup_id = context.partition("|")
            # Acted on. Any temporary backup notif_gated filed while this was
            # pending (see _run_backup_job) covers exactly the state being
            # rejected here — gone with it, same as a declined auto-scan
            # detection's own session backups. Never auto-promoted, only ever
            # explicitly promoted (backup_now_unbacked) or discarded (here) by
            # the player's own choice. Same settlement the review panel does.
            self._settle_held_back(game_id, keep=False)
            self._restore_after_regression(game_id, backup_id,
                                           freeze=(action == "force_restore"))
            return
        # Same "game_id|backup_id" shape as the restore actions above —
        # show_save_reverted (regression and unbacked alike) offers a restore
        # as its primary action and this as its one dropdown alternative, so
        # both share one context shape. Closing the alert with ✕ is not an
        # answer: the warning stays pending and the game keeps being backed
        # up as temporary copies until one of these two settles it.
        if action == "backup_now_unbacked":
            game_id, _, _bk = context.partition("|")
            # The player has explicitly said this content is fine — the
            # ONE place any temporary backup notif_gated filed while this
            # was pending (see _run_backup_job) gets promoted to real
            # history. Nothing does this automatically; this click is the
            # only thing that does.
            self._settle_held_back(game_id, keep=True)
            # Forced: the same answer given to a REGRESSION ("keep the current
            # state") must get through create_backup's regression gate, which
            # is unconditional and would hold the backup back a second time.
            self._backup_game(game_id, force_full=True)
            return
        # Same shape ("game_id|new_exe_path"), matched before anything that
        # would read the context as a plain executable path on its own.
        if (action in ("path_add_version", "path_overwrite", "path_new_game")
                or action.startswith("path_reassign:")):
            game_id, _, new_exe_path = context.partition("|")
            self._pending_path_changed.pop((game_id, new_exe_path), None)
            entry = get_library().get_by_id(game_id)
            if entry:
                if action == "path_add_version":
                    self._apply_path_add_version(entry, new_exe_path)
                elif action == "path_overwrite":
                    self._apply_path_overwrite(entry, new_exe_path)
                elif action == "path_new_game":
                    self._apply_path_new_game(entry, new_exe_path)
                else:
                    _, _, alt_id = action.partition(":")
                    alt_entry = get_library().get_by_id(alt_id)
                    if alt_entry:
                        self._apply_path_reassign(entry, alt_entry, new_exe_path)
                        entry = alt_entry
                self._show_tracking_toast_if_playing(entry.id)
            return
        # Answer to the secondary "the new path already has its own saves"
        # prompt Overwrite can raise. Same context shape again.
        if action in ("path_overwrite_confirm", "path_overwrite_keep_both"):
            game_id, _, new_exe_path = context.partition("|")
            self._resolve_overwrite_saves_conflict(
                game_id, new_exe_path, do_rebase=(action == "path_overwrite_confirm"))
            return
        # A friend's message: its notification's button opens THAT friend's page.
        if action == "open_friend_messages":
            # One turn of the event loop later, so that the notification's button has
            # finished its click (and the notification can go) before the window and
            # the panel come up.
            QTimer.singleShot(0, lambda fid=context: self._open_p2p_friends_panel(fid))
            return
        # Files are waiting for an answer: the notification's button opens the page (a turn
        # of the event loop later, as for a friend's message).
        if action == "open_p2p_receive":
            QTimer.singleShot(0, self._open_p2p_receive_with_window)
            return
        # A group's message (or its invitation, which has no group yet: the list shows it).
        if action == "open_group_messages":
            QTimer.singleShot(0, lambda gid=context: self._open_p2p_friends_panel(
                group_id=gid, bring_up=not gid, toggle=False))
            return
        if action == "add_game":
            self._auto_add_game_from_overlay(context)
        elif action == "download_saves":
            entry = get_library().get_by_exe(context)
            if entry:
                self._pending_cloud_notification.pop(entry.id, None)
                get_orchestrator().sync_game(entry.id, entry.name, entry.save_paths, direction="down", exe_path=entry.exe_path, computed_folder_name=entry.computed_folder_name, name_history=list(entry.name_history))
                self._show_tracking_toast_if_playing(entry.id)
        elif action == "continue_local_cloud_available":
            # "Continue with local saves / fork" on the plain "download your saves?" prompt: the player is NOT taking that cloud copy - a
            # different game with the same name, or a new playthrough - so the game gets a cloud folder of its own and never uploads into
            # (and mixes with) the existing one. With no same-name cloud folder to step aside from, nothing changes (as "later" did).
            entry = get_library().get_by_exe(context)
            if entry:
                self._pending_cloud_notification.pop(entry.id, None)
                try:
                    self._claim_unique_cloud_folder(entry)
                except Exception:
                    logger.debug("Could not give the game its own cloud folder", exc_info=True)
                self._show_tracking_toast_if_playing(entry.id)
        elif action == "dismiss":
            # "Later" on a cloud prompt (sync_prompt kind): the prompt
            # suppressed the launch toast, so hand over to it now.
            entry = get_library().get_by_exe(context)
            if entry:
                self._pending_cloud_notification.pop(entry.id, None)
                self._show_tracking_toast_if_playing(entry.id)
        elif action == "resolve_conflict_details":
            # Conflict notification primary: open the local-vs-cloud
            # comparison. The notification is NOT popped here — closing the
            # window without choosing has to leave the question re-summonable
            # (_handle_conflict_choice pops it once something is decided).
            entry = get_library().get_by_exe(context)
            if entry:
                self._open_conflict_dialog(entry)
        elif action in ("conflict_keep_local", "conflict_keep_cloud",
                        "conflict_keep_both"):
            # One-click resolutions from that notification's dropdown: same
            # handler as the comparison window's buttons, so "keep both"
            # still backs up locally before downloading, and "keep local"
            # still goes up-only for the rest of the session.
            entry = get_library().get_by_exe(context)
            if entry:
                self._handle_conflict_choice(entry, action.rsplit("_", 1)[1])
                self._show_tracking_toast_if_playing(entry.id)
        elif action == "homonym_library_game":
            # "That cloud folder is a different game with the same title":
            # move this game onto its own cloud-unique folder instead of
            # syncing into the other one, and don't download anything.
            entry = get_library().get_by_exe(context)
            if entry:
                self._pending_cloud_notification.pop(entry.id, None)
                self._pending_conflict_info.pop(entry.id, None)
                self._claim_unique_cloud_folder(entry)
                self._show_tracking_toast_if_playing(entry.id)
        elif action == "download_saves_unknown_game":
            # State A primary: download from the ACTUAL candidate folder (which
            # may be a suffixed variant, e.g. only Alpha_2 exists), not the
            # recomputed base name — else it would pull from an empty folder.
            stash = self._pending_cloud_verify.pop(context, None)
            _folder = ""
            if stash and stash.get("folders"):
                _folder = stash["folders"][0].get("folder", "")
            self._add_and_download_unknown(context, force_folder_name=_folder)
        elif action in ("verify_details_unknown_game", "verify_conflicts_unknown_game",
                        "verify_conflicts_known_game", "verify_details_known_game"):
            # Show what the cloud copy/copies are registered as and let the user
            # download the right one or declare a same-name different game.
            self._open_cloud_verify_dialog(context)
        elif action == "homonym_unknown_game":
            # Direct "it's a homonym" shortcut — from the State A dropdown, or as
            # State B's dropdown (where a plain keep-local has no clear folder).
            # Gives the game its OWN cloud-unique folder and skips download, same
            # as choosing homonym inside the verify dialog.
            stash = self._pending_cloud_verify.pop(context, None)
            self._add_homonym_unknown(context, (stash or {}).get("name", ""))

        elif action == "download_saves_no_local":
            # context = exe_path of known library game with no local backups / missing live saves
            entry = get_library().get_by_exe(context)
            if entry:
                self._pending_cloud_notification.pop(entry.id, None)
                # Hand-added orphan archive: same accept action, restore from
                # local index (path + name already recorded) instead of cloud.
                if self._apply_orphan_backup_to_game(entry):
                    self._show_tracking_toast_if_playing(entry.id)
                    try:
                        self._backups_page._load_games()
                        self._backups_page._refresh_list()
                    except Exception:
                        pass
                    return

                # If local backups exist in BackupManager, and cloud is offline or has no saves, restore local directly:
                from core.backup import get_backup_manager
                bm = get_backup_manager()
                owned = bm.get_backups_for_game(entry.id)
                if not owned:
                    from core.constants import get_install_folder_name
                    folder = get_install_folder_name(entry.exe_path or "", entry.name, entry.id, entry.computed_folder_name)
                    if folder:
                        owned = bm.get_backups_for_folder(folder)

                orch = get_orchestrator()
                has_cloud_saves = orch.is_online() and getattr(self, "_cloud_check_results", {}).get(entry.id, False)

                if owned and not has_cloud_saves:
                    try:
                        bm.restore_backup(owned[0].backup_id, lib_game_id=entry.id)
                    except Exception as e:
                        logger.warning(f"Failed to restore local backup for {entry.name}: {e}")
                    self._show_tracking_toast_if_playing(entry.id)
                    try:
                        self._backups_page._load_games()
                        self._backups_page._refresh_list()
                    except Exception:
                        pass
                    return

                def _on_no_local_sync_done(game_id: str, result):
                    if game_id != entry.id:
                        return
                    try:
                        orch.sync_finished.disconnect(_on_no_local_sync_done)
                    except RuntimeError:
                        pass

                    def _restore_then_toast():
                        self._restore_after_cloud_download(entry.id)
                        self._show_tracking_toast_if_playing(entry.id)

                    from PySide6.QtCore import QTimer
                    QTimer.singleShot(300, _restore_then_toast)

                orch.sync_finished.connect(_on_no_local_sync_done)
                orch.sync_game(
                    entry.id, entry.name, entry.save_paths,
                    direction="down", exe_path=entry.exe_path,
                    computed_folder_name=entry.computed_folder_name,
                    name_history=list(entry.name_history),
                )
        elif action == "continue_local_no_local":
            # Dropdown choice on the cloud notification: proceed WITHOUT
            # downloading provider saves — keep local ones. Resolves the
            # notification and hands over to the normal tracking toast
            # (parent → child notification order).
            entry = get_library().get_by_exe(context)
            if entry:
                # (persisted so the prompt is not re-shown on every restart - reversible from Settings; and, where the destination already
                # holds a same-name copy that is not this game's, its own folder, so the next sync does not upload into - and mix with - it)
                self._keep_local_no_local(entry)

        elif action == "add_game_no_download":
            # Dropdown choice on the unknown-game cloud notification (State A
            # keep-local): add to library WITHOUT downloading provider saves.
            # One cloud folder here, so the game keeps the base name (assume it's
            # the same game). The user already answered the cloud question, so
            # the launch-flow check must not immediately re-ask it. force_local_wins:
            # the game keeps the base folder (shared with the cloud copy), so its
            # first sync must upload (local wins), not download the cloud version.
            self._pending_cloud_verify.pop(context, None)
            self._auto_add_game_from_overlay(context, force_local_wins=True)
            _added = get_library().get_by_exe(context)
            if _added:
                self._suppress_cloud_prompt_once.add(_added.id)
                # Persist so the just-added game does not re-prompt for cloud
                # download on the next launch (reversible from Settings).
                self._persist_cloud_no_local_decline(_added.id, _added.name)

        elif action == "suppress_cloud_no_local":
            # "Don't show again" — permanent per-game suppression
            entry = get_library().get_by_exe(context)
            if entry:
                self._pending_cloud_notification.pop(entry.id, None)
                getattr(self, "_pending_orphan_adopt", {}).pop(entry.id, None)
                self._pending_cloud_verify.pop(context, None)
                self.__dict__.get("_pending_orphan_folder", {}).pop(entry.id, None)
                self._persist_cloud_no_local_decline(entry.id, entry.name)
                self._show_tracking_toast_if_playing(entry.id)

        elif action == "download_saves_different_machine":
            # context = exe_path. Cloud saves were last uploaded by another
            # machine; user chose to download & replace the local copy.
            entry = get_library().get_by_exe(context)
            if entry:
                self._pending_cloud_notification.pop(entry.id, None)
                orch = get_orchestrator()

                def _on_diff_machine_sync_done(game_id: str, result):
                    if game_id != entry.id:
                        return
                    try:
                        orch.sync_finished.disconnect(_on_diff_machine_sync_done)
                    except RuntimeError:
                        pass

                    def _restore_then_toast():
                        self._restore_after_cloud_download(entry.id)
                        self._show_tracking_toast_if_playing(entry.id)

                    from PySide6.QtCore import QTimer
                    QTimer.singleShot(300, _restore_then_toast)

                orch.sync_finished.connect(_on_diff_machine_sync_done)
                orch.sync_game(
                    entry.id, entry.name, entry.save_paths,
                    direction="down", exe_path=entry.exe_path,
                    computed_folder_name=entry.computed_folder_name,
                    name_history=list(entry.name_history),
                )
                self._mark_cloud_machine_confirmed(entry.id)

        elif action in ("update_renamed_game", "keep_both_renamed_game", "never_renamed_game"):
            entry = get_library().get_by_exe(context)
            if entry:
                self._pending_cloud_notification.pop(entry.id, None)
                info = self._pending_remote_rename.pop(entry.id, None)
                if info:
                    if action == "update_renamed_game":
                        self._apply_remote_rename(entry, info)
                    else:
                        self._keep_both_after_remote_rename(
                            entry, info, never=(action == "never_renamed_game"))
                self._show_tracking_toast_if_playing(entry.id)

        elif action == "decline_cloud_different_machine":
            # "Keep Local / fork" - don't re-prompt for this same cloud version again, and the game takes a cloud folder of its own
            entry = get_library().get_by_exe(context)
            if entry:
                self._decline_other_pc_saves(entry)
                self._show_tracking_toast_if_playing(entry.id)

        elif action == "open_app":
            self._show_modal_app(from_user_action=True)
        elif action == "backup_all":
            ids = [g.id for g in get_library().all_games() if g.save_paths]
            self._start_backup_all(ids, source="overlay")
        elif action == "backup_current":
            # In-game overlay "Backup": only the game(s) currently running
            for g in get_monitor().currently_playing():
                if g.save_paths:
                    self._backup_game(g.id)
                else:
                    # No confirmed paths yet (first session of an overlay-added
                    # game): back up the live-detected paths as a TEMPORARY
                    # backup instead of silently doing nothing — same logic as
                    # the periodic in-game tick.
                    self._ingame_backup_tick(g.id)
        elif action == "open_auto_scan":
            # [i] on the manual overlay: open the save-path scan panel so
            # live-detected files can be reviewed/accepted mid-game.
            playing = get_monitor().currently_playing()
            gid = playing[0].id if playing else None
            pre_scanned = None
            if gid:
                with self._bg_scan_lock:
                    pending = list(self._pending_auto_scans.get(gid, []))
                pre_scanned = pending or None
            self._note_exclusive_yield()       # before the dialog exists: see _show_modal_app
            if self._overlay is not None and getattr(self._overlay, "_rw_exclusive", False):
                self._yielded_game = 0         # the dialog is made for such a game (ui.exclusive_session): nothing is owed to it
            try:
                # Do not auto-start scan: display live tracking discoveries or open idle
                # (Over a game in exclusive fullscreen the panel has no owner: a window with an owner is made by the system in the
                # owner's band, and the owner here is the main window, hidden in the tray, in the ordinary one.)
                _owner = None if (self._overlay is not None and getattr(self._overlay, "_rw_exclusive", False)) else self
                dlg = show_auto_scan_dialog(_owner, pre_scanned, game_id=gid,
                                            user_initiated=True, auto_scan=False)
                if not dlg:
                    dlg = show_auto_scan_dialog(_owner, None, game_id=gid,
                                                user_initiated=True, auto_scan=False)
                if dlg:
                    self._track_scan_dialog(dlg)
                    self._show_blur_for_dialog(dlg)
            except Exception as e:
                logger.error(f"Open auto-scan from overlay failed: {e}")
        elif action == "quick_restore":
            # context = backup_id
            self._quick_restore_from_overlay(context)

    def _quick_restore_from_overlay(self, backup_id: str):
        """Execute a quick restore in a background thread to avoid UI freeze."""
        import threading
        def _do_restore():
            from core.backup import get_backup_manager
            mgr = get_backup_manager()
            bk = mgr.get_backup(backup_id)
            # (the library game this backup belongs to on THIS PC, for a copy
            # that kept another PC's id: see _restore_game_by_id)
            _lib = get_library().get_by_id(bk.game_id) if bk else None
            result = mgr.restore_backup(
                backup_id, lib_game_id=bk.game_id if _lib is not None else "")
            game_name = ""
            if bk:
                # Remember what WE put there: landing on that exact state is
                # the intended outcome, and must not read as a regression.
                # Only here — the game id comes from the backup, not from the
                # overlay context, which carries just the backup id. Both
                # the in-memory dict (this session, immediate) and the
                # persisted flag on the backup entry itself (survives an
                # app restart — see mark_last_restored) are kept.
                self._last_restored[bk.game_id] = backup_id
                mgr.mark_last_restored(bk.game_id, backup_id)
                entry = get_library().get_by_id(bk.game_id)
                game_name = entry.name if entry else ""
            # Thread-safe append with lock
            with self._restore_lock:
                self._quick_restore_results.append((result.success, game_name))
            from PySide6.QtCore import QMetaObject, Qt
            try:
                QMetaObject.invokeMethod(
                    self, "_on_quick_restore_done",
                    Qt.ConnectionType.QueuedConnection,
                )
            except RuntimeError:
                logger.debug("Quick restore: MainWindow destroyed before result delivery")

        threading.Thread(target=_do_restore, daemon=True).start()

    @Slot()
    def _on_quick_restore_done(self):
        with self._restore_lock:
            if not self._quick_restore_results:
                return
            try:
                success, game_name = self._quick_restore_results.popleft()
            except IndexError:
                return
        if self._overlay:
            self._overlay.show_restore_result(success, game_name)

    def _show_modal_app(self, from_user_action: bool = False):
        """Show SaveSync app with modal blur background — overlay style, never steals focus.
        
        Should only be called when the user explicitly requests it (open_app button).
        from_user_action guards against accidental calls from focus events.
        """
        if not from_user_action:
            logger.debug("_show_modal_app: ignoring call not from user action")
            return
        try:
            if self._is_modal_mode:
                self._hide_modal_app()

            # The dimmed backdrop - and a window that is always on top and never takes the focus - exist so that the app can be opened OVER
            # A GAME without taking the game away. With no game being played there is nothing to protect and the backdrop only gets in the
            # way: the app opens as the ordinary window it is.
            if not self._game_in_front():
                self.show_and_raise()
                logger.debug("Open App: no game is being played - the app opens as an ordinary window, without the backdrop")
                return

            self._is_modal_mode = True

            # Save game foreground before we touch anything
            _saved_fg = None
            if platform.system() == "Windows":
                try:
                    import ctypes
                    _saved_fg = ctypes.windll.user32.GetForegroundWindow()
                except Exception:
                    pass

            # A game in exclusive fullscreen cannot share the screen with the app: any window shown over it
            # takes it back to the desktop. So unlike the borderless case the game is not handed the front
            # again below - the app opens in front, the game waits, and is put back when the app closes.
            exclusive = self._note_exclusive_yield()

            # A game in exclusive fullscreen is in front and the overlay is up as a real window over it: the app opens the
            # one way that does not take the game out of exclusive mode (ui.exclusive_app) - frameless, in the higher
            # band, over the real dimmed backdrop. The game is never taken out of exclusive mode, so there is nothing to
            # give back afterwards.
            if exclusive and self._overlay is not None and getattr(self._overlay, "_rw_exclusive", False):
                from ui import exclusive_app
                state = exclusive_app.enter(self, self._blur_modal, self._yielded_game, on_close=self._hide_modal_app)
                if state:
                    self._rw_modal_state = state
                    self._yielded_game = 0
                    logger.debug("SaveSync shown over exclusive fullscreen as a window (frameless, in the higher band)")
                    return

            # Show blur modal background (X11: after the window and directly UNDER it - see _show_backdrop_placed)
            x11_backdrop = self._x11_backdrop()
            if self._blur_modal and not x11_backdrop:
                self._blur_modal.show_animated()

            # Make main window visible without activating (overlay-like)
            base_flags = self._original_window_flags if self._original_window_flags is not None else self.windowFlags()
            new_flags = base_flags | Qt.WindowType.WindowStaysOnTopHint
            self.setWindowFlags(new_flags)

            if self.isMinimized():
                self.showNormal()
            elif not self.isVisible():
                self.show()
            else:
                self.show()  # re-apply flags

            if x11_backdrop and self._blur_modal:
                self._show_backdrop_placed(self)

            # Force topmost without stealing focus (same as overlay)
            self._ensure_modal_topmost()
            if platform.system() != "Windows":
                self._start_backdrop_keeper()

            if exclusive:
                self.raise_()
                self.activateWindow()

            # Restore game foreground if we stole it
            if _saved_fg and not exclusive and platform.system() == "Windows":
                try:
                    import ctypes
                    current = ctypes.windll.user32.GetForegroundWindow()
                    our_hwnd = int(self.winId())
                    if current == our_hwnd and _saved_fg != our_hwnd:
                        ctypes.windll.user32.SetForegroundWindow(_saved_fg)
                except Exception:
                    pass

            logger.info("SaveSync shown in modal mode (overlay-like)")

        except Exception as e:
            logger.error(f"Failed to show modal app: {e}")
            self.show_and_raise()

    def _hide_modal_app(self):
        """Hide modal blur background and exit modal mode.
        Guard against re-entry, skip show()/hide() flash."""
        if not self._is_modal_mode:
            return  # already exited modal mode
        try:
            self._is_modal_mode = False

            state = getattr(self, "_rw_modal_state", None)
            if state is not None:
                self._rw_modal_state = None
                from ui import exclusive_app
                exclusive_app.leave(self, self._blur_modal, state)
                self._release_idle_documents(force_all=True)
                logger.debug("SaveSync modal mode ended (it was open over exclusive fullscreen)")
                return

            # Force-hide blur immediately (no async animation that can linger)
            if self._blur_modal:
                self._blur_modal.force_hide()

            # Restore original window flags — defer application to next show
            restore_flags = self._original_window_flags if self._original_window_flags is not None else (self.windowFlags() & ~Qt.WindowType.WindowStaysOnTopHint)
            self.setWindowFlags(restore_flags)

            # Just hide — don't show()+hide() which causes flash
            self.hide()
            self._release_idle_documents(force_all=True)
            from ui.helpers import trim_process_memory
            QTimer.singleShot(200, lambda: trim_process_memory(full=True))

            logger.info("SaveSync modal mode ended - minimized to tray")
            self._return_to_exclusive_game()

        except Exception as e:
            logger.error(f"Failed to hide modal app: {e}")

    def _ensure_modal_topmost(self):
        """Ensure the main window stays on top in modal mode."""
        if not self._is_modal_mode:
            return
            
        try:
            import platform
            if platform.system() == "Windows":
                import ctypes

                # Get window handle
                hwnd = int(self.winId())

                # Set window flags
                user32 = ctypes.windll.user32
                SWP_NOSIZE = 0x0001
                SWP_NOMOVE = 0x0002
                SWP_NOACTIVATE = 0x0010
                HWND_TOPMOST = -1
                
                # Apply topmost
                user32.SetWindowPos(
                    hwnd, HWND_TOPMOST,
                    0, 0, 0, 0,
                    SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE
                )
            else:
                self._keep_backdrop_under_app()
        except Exception as e:
            logger.debug(f"Failed to ensure modal topmost: {e}")

    @staticmethod
    def _x11_backdrop() -> bool:
        """The dimmed backdrop is an X11 window that has to be PLACED (it is override-redirect: the window manager leaves it where it is put)."""
        if platform.system() == "Windows":
            return False
        try:
            from PySide6.QtGui import QGuiApplication
            return QGuiApplication.platformName() == "xcb"
        except Exception:
            return False

    def _show_backdrop_placed(self, target, tries: int = 0) -> None:
        """X11: show the dimmed backdrop already UNDER *target* (the app, or a dialog), never over it. It used to be shown first and raised over
        everything - show_animated ends with a raise - and put under the window a moment later: the dim over the panel "for a moment" (it
        fades in over 200 ms, about half there after 40). Now it is created without being shown, put directly under the window's frame, and
        only then shown, without the raise. A window the manager has not framed yet is waited for (a few beats); the keeper (below) holds
        the order from there."""
        blur = self._blur_modal
        try:
            if blur is None or not ((self._is_modal_mode and target is self) or self._blur_dialog is target):
                return                                   # (the modal ended, or another dialog took over, meanwhile)
            from ui.x11_fullscreen import stack_below, stack_index, x11_id
            from PySide6.QtGui import QGuiApplication
            blur.create()                                # (the native window, not shown)
            QGuiApplication.sync()
            target_id, blur_id = x11_id(target), x11_id(blur)
            _framed = target.isVisible() and target_id in stack_index([target_id])
            logger.debug("backdrop placement try %d: target %s %#x visible=%s framed=%s", tries, type(target).__name__, target_id,
                         target.isVisible(), _framed)
            if _framed and stack_below(blur_id, target_id):
                self._backdrop_good_beats, self._backdrop_hold_since = 0, time.monotonic()
                # Mapped as a 1 px window off-screen: showing a full-screen translucent window for the first time takes ~100 ms (measured: 105),
                # and for all of that it sat on TOP of the stack, over the panel. A 1 px window shows at once and nobody can see it; it is
                # grown to the screens only once it is under the window.
                # restrict_to, not setGeometry: showing the window makes Qt report its screen, and the screen-changed handler stretches it over
                # the monitors (_update_geometry) in the middle of show() - the full-size window on top, measured, for the whole of those ~130 ms.
                from PySide6.QtCore import QRect
                prev_rect = blur._only_rect
                blur.restrict_to(QRect(-6000, -6000, 1, 1))
                blur.show_animated(raise_after_show=False, hold_fade=True, keep_geometry=True)   # (invisible until its place has stayed right)
                # Mapping the window puts it back on TOP of the stack (measured: placed at 1, 38 after show()). Under the window again before the
                # event loop runs, i.e. before anything has been painted into it: a mapped window with nothing in it shows nothing.
                QGuiApplication.sync()
                _again = stack_below(blur_id, target_id)
                blur.restrict_to(prev_rect)              # (the full size again - already under the window)
                logger.debug("backdrop shown under %#x after try %d (restacked after show: %s)", target_id, tries, _again)
                self._start_backdrop_keeper()
                # The fade-in is held (opacity 0) until the keeper has seen the place stay right. Whatever the keeper does - it stops when it cannot
                # find the windows, or fails - a backdrop must never be left invisible: released after 0.9 s in any case.
                QTimer.singleShot(900, lambda b=blur: self._release_backdrop_fade(b))
                return
            if tries < 14:                               # (about 600 ms: the window manager frames a window within a few ms)
                QTimer.singleShot(8 if tries < 4 else 50, lambda: self._show_backdrop_placed(target, tries + 1))
                return
            logger.debug("backdrop could not be placed before showing it (target %#x): shown as before", target_id)
            blur.show_animated()                         # (could not be placed: shown as before - the keeper puts it right)
            self._start_backdrop_keeper()
        except RuntimeError:
            pass                                         # (a window was deleted in the meantime)
        except Exception:
            logger.debug("could not place the backdrop before showing it", exc_info=True)
            try:
                blur.restrict_to(None)                   # (X11 only: it was never restricted to a monitor)
                blur.show_animated()
            except RuntimeError:
                pass

    @staticmethod
    def _release_backdrop_fade(blur) -> None:
        try:
            blur.release_fade()
        except RuntimeError:
            pass                                         # (the widget was deleted in the meantime)

    def _backdrop_fade_check(self, blur, good: bool) -> None:
        """The backdrop is shown at opacity 0 and fades in only when its place has been right for two beats in a row (the window manager
        re-stacks a window a few milliseconds AFTER it was shown - the dialog's own raise - and a dim fading in over it was the flash),
        or after 0.7 s whatever happens, so that a place that cannot be got right never leaves the screen undimmed."""
        try:
            if not blur.fade_held():
                return
            self._backdrop_good_beats = (getattr(self, "_backdrop_good_beats", 0) + 1) if good else 0
            if self._backdrop_good_beats >= 2 or time.monotonic() - getattr(self, "_backdrop_hold_since", 0.0) > 0.7:
                blur.release_fade()
        except RuntimeError:
            pass

    def _start_backdrop_keeper(self) -> None:
        """X11: while the dimmed backdrop is up, its place in the stacking order is kept (_keep_backdrop_order)."""
        if platform.system() == "Windows":
            return
        timer = getattr(self, "_backdrop_keeper", None)
        if timer is None:
            timer = self._backdrop_keeper = QTimer(self)
            timer.setInterval(250)
            timer.timeout.connect(self._keep_backdrop_order)
        if not timer.isActive():
            timer.start()
        # At once, and again while the window manager frames what was just shown. The backdrop fades in over 200 ms (about half there after
        # 40) and is ABOVE the panel until it is placed under it: a dim over the panel "for a moment".
        self._keep_backdrop_order()
        for delay in (8, 20, 45, 90):
            QTimer.singleShot(delay, self._keep_backdrop_order)

    def _keep_backdrop_under_app(self) -> None:
        self._start_backdrop_keeper()

    def _keep_backdrop_under_dialog(self, dlg) -> None:
        self._start_backdrop_keeper()

    def _keep_backdrop_order(self) -> None:
        """X11, while the dimmed backdrop is up. From the top: the window of ours it is for (the app, or the topmost dialog), the backdrop,
        the pins, the game. The backdrop is an override-redirect window, and a window manager restacks ITS frames - when one is clicked or
        raised - and leaves such a window where it was: the app opened beneath its own vignette, the extended scan sank it under the
        game (the dim was gone), and a pin that was clicked was raised over the dialog. So it is asserted four times a second, and
        only while the backdrop is on screen."""
        blur = self._blur_modal
        timer = getattr(self, "_backdrop_keeper", None)
        try:
            from PySide6.QtGui import QGuiApplication
            if blur is None or not blur.isVisible() or QGuiApplication.platformName() != "xcb":
                if timer is not None:
                    timer.stop()
                return
            from PySide6.QtWidgets import QDialog, QMainWindow
            from ui.x11_fullscreen import stack_below, stack_index, x11_id
            QGuiApplication.sync()                       # (what Qt has just shown reaches the server before ours asks about it)
            ours = [w for w in QApplication.topLevelWidgets()
                    if w is not blur and w.isVisible() and isinstance(w, (QMainWindow, QDialog))]
            if not ours:
                return
            ids = [x11_id(w) for w in ours]
            blur_id = x11_id(blur)
            pins = []
            try:
                from ui.widgets.pins import get_pin_manager
                pins = [p for p in get_pin_manager().all_items() if p.isVisible()]
            except Exception:
                pass
            pin_ids = [x11_id(p) for p in pins]
            order = stack_index(ids + pin_ids + [blur_id])
            placed = [(w, wid) for w, wid in zip(ours, ids) if wid in order]
            if not placed:
                return
            target, target_id = max(placed, key=lambda pair: order[pair[1]])
            # A pin the window manager manages and has raised over that window (it was clicked): the window goes back over it.
            if any(not p._x11_bypass and order.get(pid, -1) > order[target_id] for p, pid in zip(pins, pin_ids)):
                self._backdrop_fade_check(blur, False)
                target.raise_()
                return                                   # (the next beat puts the backdrop under it)
            blur_idx = order.get(blur_id, -1)
            correct = (order[target_id] - blur_idx == 1
                       and all(order.get(pid, -1) < blur_idx for p, pid in zip(pins, pin_ids) if p._x11_bypass))
            if not correct:
                stack_below(blur_id, target_id)
                for p, pid in zip(pins, pin_ids):
                    if p._x11_bypass:
                        stack_below(pid, blur_id)        # (an override-redirect pin can be placed: under the backdrop, over the game)
            self._backdrop_fade_check(blur, correct)
        except RuntimeError:
            pass                                         # (a window was deleted in the meantime)
        except Exception:
            logger.debug("could not keep the backdrop in order", exc_info=True)

    def _game_in_front(self) -> bool:
        """Is a game being played? SaveSync tracks one, or the overlay is up over one, or a fullscreen window is in front (a game that is
        not in the library is a game all the same - the one the queue asks about)."""
        try:
            if self._is_game_running():
                return True
            ov = self._overlay
            if ov is not None and (ov.presented_game() or ov._fullscreen_game_in_front()):
                return True
        except Exception:
            logger.debug("could not tell whether a game is being played", exc_info=True)
        if platform.system() != "Windows":
            try:
                from ui.x11_fullscreen import fullscreen_window_in_front
                return bool(fullscreen_window_in_front())
            except Exception:
                return False
        return False

    def _show_blur_for_dialog(self, dlg):
        """Back a game-friendly dialog with the same blur vignette used when
        the app itself is opened in-game, and tear it down with the dialog.

        Used by overlay actions that open a standalone dialog over a running
        game (e.g. the [i] save-path scan panel) instead of the full modal app.
        """
        if dlg is None or not self._blur_modal:
            return
        if not self._game_in_front():
            return                                       # (no game: an ordinary dialog, nothing dimmed)
        self._blur_dialog = dlg
        self._blur_exclusive = False
        if self._overlay is not None and getattr(self._overlay, "_rw_exclusive", False):
            from ui import exclusive_app
            self._blur_exclusive = exclusive_app.show_backdrop(self._blur_modal, self._overlay.presented_game())
        if not self._blur_exclusive:
            if self._x11_backdrop():
                self._show_backdrop_placed(dlg)
            else:
                self._blur_modal.show_animated()
        # Both the blur and the dialog live in the topmost band — re-raise
        # the dialog so it sits above the vignette, not under it.
        # (Not on X11: the backdrop was placed directly under the dialog, and asking the window manager to raise the dialog's frame re-stacks
        # its frames against the override-redirect backdrop - the dim over the panel for a moment.)
        if not self._x11_backdrop():
            dlg.raise_()
        if platform.system() != "Windows":
            self._start_backdrop_keeper()                 # (X11: the backdrop goes under the dialog now, not a moment later)
        dlg.destroyed.connect(lambda *_, d=dlg: self._on_blur_dialog_gone(d))

    def _on_blur_dialog_gone(self, dlg=None):
        # Only the dialog that currently owns the backdrop may tear it down —
        # opening the panel twice re-points _blur_dialog, and the first
        # dialog's destroy must not kill the blur under the second one.
        if dlg is not None and self._blur_dialog is not None \
                and dlg is not self._blur_dialog:
            return
        self._blur_dialog = None
        # Leave the backdrop alone if the full modal app owns it.
        if self._blur_modal and not self._is_modal_mode:
            self._blur_modal.force_hide()
            if getattr(self, "_blur_exclusive", False):
                from ui import exclusive_app
                exclusive_app.hide_backdrop(self._blur_modal)
                self._blur_exclusive = False
            self._return_to_exclusive_game()

    def _note_exclusive_yield(self) -> bool:
        """An overlay button is about to show a window of the app. If the click came from the picture
        over a game in exclusive fullscreen, that window will take the game out of exclusive mode (it
        cannot share the screen); remember the game so it can be put back in front when the app is
        done (_return_to_exclusive_game). True when that is the case."""
        game = self._overlay.presented_game() if self._overlay is not None else 0
        if game:
            self._yielded_game = game
            logger.debug("The app is opened over a game in exclusive fullscreen: the game makes room, "
                         "and is put back in front when the app closes")
        return bool(game)

    def _return_to_exclusive_game(self) -> None:
        """The app (or its dialog) that was opened over a game in exclusive fullscreen is closed: give
        the screen back to the game. Only if the player is still looking at SaveSync, or at nothing in
        particular: if they have gone to another program in the meantime they are not dragged back."""
        game, self._yielded_game = self._yielded_game, 0
        if not game or platform.system() != "Windows":
            return
        try:
            import ctypes
            import os
            from ctypes import wintypes
            user32 = ctypes.WinDLL("user32")
            user32.GetForegroundWindow.restype = wintypes.HWND
            for fn in (user32.IsWindow, user32.IsIconic, user32.SetForegroundWindow):
                fn.argtypes = [wintypes.HWND]
            user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
            user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
            if not user32.IsWindow(game):
                return
            front = user32.GetForegroundWindow()
            if front:
                pid = wintypes.DWORD(0)
                user32.GetWindowThreadProcessId(front, ctypes.byref(pid))
                if pid.value != os.getpid():
                    logger.info("The app closed, but the player is in another program: the game is not brought back")
                    return
            if user32.IsIconic(game):
                user32.ShowWindow(game, 9)                  # SW_RESTORE
            user32.SetForegroundWindow(game)
            logger.debug("The app closed: the game is back in front")
        except Exception:
            logger.debug("Could not return to the game after the app closed", exc_info=True)

    def _on_blur_background_clicked(self):
        """Handle clicks on the blur modal background."""
        # Outside modal mode the blur may be backing a standalone dialog:
        # clicking the vignette dismisses it (its destroyed hook hides the
        # blur), mirroring how the same click closes the modal app.
        dlg = self._blur_dialog
        if dlg is not None and not self._is_modal_mode:
            try:
                dlg.close()
            except RuntimeError:
                self._on_blur_dialog_gone()
            return
        # Close modal when background is clicked
        self._hide_modal_app()  # This now minimizes to tray

    def _on_focus_changed(self, focused_object):
        """Handle focus changes to maintain modal behavior.
        Check if ANY app window is active before hiding.
        Guarded against re-entrancy to prevent signal loops from
        SetForegroundWindow re-emitting the focus change."""
        if not self._is_modal_mode:
            return
        if getattr(self, "_rw_modal_state", None) is not None:
            return          # opened over a game in exclusive fullscreen: it never has the focus, by design
        # Only react if the main window is actually visible (i.e. open_app was
        # clicked and the app was brought to foreground).  If the window is
        # hidden we are NOT in a visible modal session, so ignore focus events.
        if not self.isVisible():
            return
        if getattr(self, '_handling_focus_change', False):
            return
        self._handling_focus_change = True
        try:
            # Check if focus moved away from our app
            if focused_object is None:
                # Focus lost - check if it's because user switched applications
                import platform
                if platform.system() == "Windows":
                    try:
                        from PySide6.QtWidgets import QApplication
                        if QApplication.activeWindow() is not None:
                            return
                        import ctypes
                        user32 = ctypes.windll.user32
                        foreground_hwnd = user32.GetForegroundWindow()
                        our_hwnd = int(self.winId())

                        # Also exclude the blur overlay window itself — it is a
                        # Tool/FramelessWindowHint window that can briefly become
                        # foreground during show/hide transitions.
                        blur_hwnd = 0
                        try:
                            if self._blur_modal and self._blur_modal.isVisible():
                                blur_hwnd = int(self._blur_modal.winId())
                        except (RuntimeError, Exception):
                            pass

                        if foreground_hwnd in (our_hwnd, blur_hwnd):
                            return  # still our window/overlay — do nothing

                        if foreground_hwnd != our_hwnd:
                            # User switched to another application.
                            def _safe_hide():
                                try:
                                    if not self.isVisible():
                                        return
                                    self._hide_modal_app()
                                except RuntimeError:
                                    pass
                            QTimer.singleShot(100, _safe_hide)
                    except Exception:
                        pass
        finally:
            self._handling_focus_change = False

    def schedule_launcher_exe_resolve(self, game_id: str, url: str,
                                      game_name: str = "",
                                      shortcut_dir: str = "",
                                      timeout: int = 30):
        """Find the real exe for a launcher URL on a worker thread.

        The fuzzy disk walk often takes many seconds — never run it on the
        GUI thread. When an exe is found, ``launcher_exe_resolved`` updates
        the library entry (exe_path + keep URL in appid for launching).
        """
        if not game_id or not url:
            return
        import threading
        import time
        from pathlib import Path
        from core.resolvers import (
            find_executable_by_fuzzy_name, get_appid_from_url,
            parse_launcher_url, _get_suggested_exe_search_paths,
            _get_default_exe_search_paths, _get_launcher_install_paths,
        )

        def _bg(gid=game_id, launch_url=url, name=game_name, sdir=shortcut_dir):
            exe_found = ""
            try:
                if not parse_launcher_url(launch_url):
                    self.launcher_exe_resolved.emit(gid, launch_url, "")
                    return
                deadline = time.monotonic() + timeout
                appid = get_appid_from_url(launch_url) or ""
                paths = list(_get_suggested_exe_search_paths())
                if sdir:
                    sd = Path(sdir)
                    if sd.exists() and sd not in paths:
                        paths.insert(0, sd)
                # Prefer launcher install roots, then the wide default set.
                try:
                    for _dirs in _get_launcher_install_paths().values():
                        for d in _dirs:
                            p = Path(d)
                            if p.exists() and p not in paths:
                                paths.append(p)
                except Exception:
                    pass
                try:
                    for d in _get_default_exe_search_paths():
                        p = Path(d)
                        if p.exists() and p not in paths:
                            paths.append(p)
                except Exception:
                    pass
                if name and time.monotonic() < deadline:
                    hit = find_executable_by_fuzzy_name(
                        name, paths, deadline=deadline)
                    if hit:
                        exe_found = str(hit)
                if not exe_found and appid and time.monotonic() < deadline:
                    hit = find_executable_by_fuzzy_name(
                        appid, paths, deadline=deadline)
                    if hit:
                        exe_found = str(hit)
            except Exception as e:
                logger.debug(f"Background launcher exe resolve failed: {e}")
            self.launcher_exe_resolved.emit(gid, launch_url, exe_found)

        threading.Thread(target=_bg, daemon=True).start()

    @Slot(str, str, str)
    def _on_launcher_exe_resolved(self, game_id: str, url: str, exe_path: str):
        """Apply a background URL→exe hit to the library entry."""
        if not exe_path:
            return
        from core.resolvers import is_launcher_url
        from core.library import get_library
        lib = get_library()
        entry = lib.get_by_id(game_id)
        if entry is None:
            return
        # Do not clobber a path the user already set by hand.
        cur = (entry.exe_path or "").strip()
        if cur and not is_launcher_url(cur) and Path(cur).exists():
            return
        entry.exe_path = exe_path
        # Launch URL stays in appid — never move it into exe_path.
        if url:
            entry.appid = url
        try:
            entry.record_exe_hints(exe_path)
        except Exception:
            pass
        lib.update_game(entry)
        logger.info(f"Resolved launcher URL for '{entry.name}' → {exe_path}")
        try:
            get_monitor().start_tracking(entry, exe_path)
        except Exception:
            pass
        try:
            self._library_page.refresh_game_status(game_id)
        except Exception:
            pass

    def _auto_add_game_from_overlay(self, exe_path: str, force_folder_name: str = "",
                                    force_local_wins: bool = False,
                                    announce: bool = True):
        """Automatically add a game to library from overlay detection.

        *announce*: confirm on the overlay. The Overview's carousel adds the
        same way and confirms in the page instead (False).

        *force_folder_name*, when given, pins the game's sync/backup folder (used
        by the cloud-verify flow: adopt a specific cloud folder on "download", or
        take a cloud-unique one on "homonym"). add_game keeps it as long as it's
        free locally.

        *force_local_wins* marks the game so its NEXT sync uploads (local wins)
        instead of a plain "auto" sync that could download a newer cloud copy —
        set for the "keep local saves" choices."""
        from core.library import get_library, GameEntry
        from core.monitor import get_monitor, get_pending_appid
        from core.resolvers import get_appid_from_url, is_launcher_url

        # An Unreal game is a small launcher and the packaged game binary it starts. The one added is the game binary: it
        # owns the window and the saves and stays running for the whole session (a launcher that exits right after
        # starting the game would end the session at once). The launcher is still recognised afterwards: its name is
        # recorded as a hint, and it is one of the same game's programs.
        if exe_path and not is_launcher_url(exe_path):
            chosen = self._program_to_add(exe_path)
            if chosen != exe_path:
                logger.info(f"{exe_path} is one of the programs of a game: {chosen} is added (it owns the game)")
                exe_path = chosen

        # Launcher URL: keep it in appid for launching; leave exe_path empty
        # until the background fuzzy search finds the real file. Never store
        # steam://… (etc.) as exe_path.
        original_url = exe_path if exe_path and is_launcher_url(exe_path) else None
        appid = None
        game_name = None
        if original_url:
            appid = original_url
            game_name = get_pending_appid(original_url)
            exe_path = ""

        # Extract game name from executable — prefer detected name from
        # overlay; a queued (no longer running) detection falls back to the
        # name recorded in the unknown-game history.
        from core.save_detector import derive_display_name as _derive_name
        pending_key = original_url or exe_path
        pending_name = self._pending_unknown.get(pending_key) if pending_key else None
        if not pending_name and pending_key:
            pending_name = next(
                (h.get("name") for h in get_config().get("unknown_game_history", [])
                 if isinstance(h, dict) and h.get("exe") == pending_key and h.get("name")),
                None)
        if original_url:
            name = game_name or pending_name or get_appid_from_url(original_url) or "Game"
        else:
            name = game_name or pending_name or _derive_name(exe_path)

        # Try to get appid from pending (detected from parent process)
        if not appid:
            appid = get_pending_appid(exe_path) if exe_path else None
        if not appid and exe_path:
            # Nothing was remembered at detection (the app was restarted since, or the game is added from the queue later): Steam's log still
            # holds the URL it started this program with, and a Steam game says which one it is by where it sits.
            from core.launch_urls import url_for_exe
            from core.resolvers import launcher_url_for_exe
            appid = url_for_exe(exe_path) or launcher_url_for_exe(exe_path)

        # Create new game entry
        entry = GameEntry(
            name=name,
            exe_path=exe_path,
            save_paths=[],  # Will be detected via auto-scan on exit
            requires_confirmation=True,  # Will trigger auto-scan dialog on exit
            save_paths_confirmed=False,
            last_backed_up=None,
            last_synced=None,
            playtime_seconds=0,
            machine_id=None,
            suppressed_overlay=False,
            appid=appid,
        )

        # The names as found on disk — release folder and executable stem —
        # kept for matching, never for display.
        if exe_path:
            entry.record_exe_hints(exe_path)

        if appid:
            logger.info(f"Auto-adding game with launcher appid: {appid}")

        if force_folder_name:
            # Pin the sync/backup folder (cloud-verify flow). add_game still
            # runs its local-uniqueness check, but won't change a locally-free
            # name — so an adopted cloud folder (or a cloud-unique homonym one)
            # is preserved.
            entry.computed_folder_name = force_folder_name

        # Persist the local-wins flag BEFORE add_game so it's stored before the
        # monitor starts tracking (no window where a sync could fire without it).
        entry.pending_local_wins = force_local_wins

        # Running right now — the process is still up, so the user is playing
        # it. A queued detection (an app noticed earlier, offered again from the
        # badge or the Overview) may be long gone: nothing was played, and
        # nothing is there to track.
        running_now = bool(original_url
                           or (pending_key and pending_key in self._pending_unknown))

        # Stamped BEFORE add_game so the very first write to disk already
        # carries it: afterwards the answer depended on the monitor
        # late-matching the running process, and when that did not happen the
        # game sat in the library reading "never played" while it was on screen.
        if running_now:
            entry.mark_played()

        # Add to library
        get_library().add_game(entry)

        # Start tracking only when we already know a real process path — and
        # there is a process to follow.
        monitor = get_monitor()
        if exe_path and running_now:
            monitor.start_tracking(entry, exe_path)

        # Remove from pending unknown list — and from the shared queue, so
        # neither the overlay's carousel nor the Overview's banner keeps
        # offering a game that is in the library now.
        if pending_key:
            from ui.unknown_history import remove_entry
            for exe in self._install_siblings(pending_key):
                self._pending_unknown.pop(exe, None)
                remove_entry(exe)
        if original_url:
            self._pending_unknown.pop(original_url, None)

        logger.info(f"Auto-added game to library: {name}")

        if original_url:
            self.schedule_launcher_exe_resolve(
                entry.id, original_url, game_name=name or "")

        # Show only the "added" confirmation here. The tracking notification
        # is deliberately NOT chained from this overlay any more: adding the
        # game triggers the monitor's game_launched flow (via refresh_tracked,
        # guarded by the parent/child ancestor check), which runs the cloud-
        # saves check FIRST and only then shows the single tracking toast —
        # chaining a second one from here is what produced the duplicate.
        if self._overlay and announce:
            from core.engines.game_engine import engine_display, engine_for_game
            self._overlay.show_game_added(
                name, exe_path or original_url or "", then_track=False,
                engine=engine_display(engine_for_game(entry)))
        return entry

    def _retitle_backups_from_library(self):
        try:
            bm = get_backup_manager()
            n = bm.retitle_rows_from_library()
            if n:
                logger.info(f"Backups retitled to the library's current names: {n} game(s)")
            # The old titles the rows now remember belong on the game's own history too.
            m = bm.merge_row_names_into_library()
            if m:
                logger.info(f"Former names restored to the library history: {m} game(s)")
            # Numbered folders an earlier version left EMPTY have nothing behind
            # them; one holding an archive is never touched here.
            gone = bm.remove_empty_legacy_folders()
            if gone:
                logger.info(f"Removed {gone} empty numbered backup folder(s)")
        except Exception:
            logger.debug("Retitling backups failed", exc_info=True)

    def _on_overview_unknown_add(self, exe_path: str):
        """"Add to Library" on the Overview's carousel: the overlay's own add,
        confirmed in the status bar instead of on the overlay."""
        entry = self._auto_add_game_from_overlay(exe_path, announce=False)
        if entry is not None:
            self._status_bar.showMessage(
                t("unknown_history.banner_added", name=entry.name), 5000)

    def _on_unknown_trash(self, exe_path: str):
        """The bin on the unknown-game queue (the overlay's and the Overview's): this game leaves the queue
        WITHOUT being banned. Nothing is added to the suppress list, and nothing that makes the next launch
        be announced is touched - the session guard clears itself when the process exits - so the next time
        it runs the player is asked again.

        An Unreal game that is two programs (see same_unreal_install) leaves as one: the sibling is also
        dropped from the queue and from the session map the hotkey offers from, or the game just binned
        would be offered again by its other half. Nothing else in the queue is touched."""
        from ui.unknown_history import remove_entry
        siblings = self._install_siblings(exe_path)
        for exe in siblings:
            self._pending_unknown.pop(exe, None)
            remove_entry(exe)
        logger.info(f"Removed from the unknown-game queue (not banned): {exe_path}"
                    + (f" (and {len(siblings) - 1} other program(s) of the same install)" if len(siblings) > 1 else ""))

    def _install_siblings(self, exe_path: str) -> set:
        """*exe_path* and every other program of the same Unreal game that is waiting - in the session map
        the hotkey offers from, or in the queue. One game, however many programs it starts."""
        from core.exe_stems import same_unreal_install
        from ui.unknown_history import pending_entries
        found = {exe_path}
        found.update(k for k in list(self._pending_unknown) if same_unreal_install(k, exe_path))
        found.update(e["exe"] for e in pending_entries() if e.get("exe") and same_unreal_install(e["exe"], exe_path))
        try:
            from core.monitor import get_monitor
            found.update(get_monitor().related_programs(exe_path))
        except Exception:
            pass
        return found

    def _foreground_exe(self) -> str:
        """The program that owns the window in front right now ("" when it cannot be told)."""
        try:
            import ctypes
            import psutil
            from ctypes import wintypes
            if platform.system() != "Windows":
                return ""
            user32 = ctypes.WinDLL("user32")
            user32.GetForegroundWindow.restype = wintypes.HWND
            user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), ctypes.byref(pid))
            return psutil.Process(pid.value).exe() if pid.value else ""
        except Exception:
            return ""

    def _program_to_add(self, exe_path: str) -> str:
        """Of the programs that make up one game, the one to put in the library. The game binary of an Unreal install; for any
        other pair, the related program that owns the window in front (a launcher that exits after starting the game, or sits
        idle, owns none); otherwise the one that was announced."""
        from core.exe_stems import unreal_install_root
        group = self._install_siblings(exe_path)
        if len(group) < 2:
            return exe_path
        if unreal_install_root(exe_path) is not None:
            return exe_path
        binary = next((e for e in group if unreal_install_root(e) is not None), None)
        if binary:
            return binary
        front = self._foreground_exe()
        if front:
            norm = lambda p: str(p).replace("\\", "/").casefold()
            owner = next((e for e in group if norm(e) == norm(front)), None)
            if owner:
                return owner
        return exe_path

    def _on_suppress_overlay(self, exe_path: str):
        config = get_config()
        suppressed = config.get("suppressed_overlay_apps", [])
        # An Unreal game is two programs that start together: answering for one answers for the game.
        changed = False
        for exe in self._install_siblings(exe_path):
            if exe not in suppressed:
                suppressed.append(exe)
                changed = True
        if changed:
            config.set("suppressed_overlay_apps", suppressed)
        from ui.unknown_history import remove_entry
        for exe in self._install_siblings(exe_path) | {exe_path}:
            # Also remove from pending so post-exit dialog never fires
            self._pending_unknown.pop(exe, None)
            self._session_shown_exes.discard(exe)
            # Drop it from the persisted unknown-game queue too: a suppressed
            # app must stop counting on the overlay badge and disappear from
            # every view of the queue — the overlay's carousel and the Overview's
            # banner both hear about it from here.
            remove_entry(exe)

    # ── Hotkeys ───────────────────────────────────────────────────────────────

    def _setup_hotkeys(self):
        """Bind the one hotkey this app has, replacing whatever was bound.

        unregister_all first: the manager keys bindings by hotkey string, so
        a config replaced wholesale (reset, import, snapshot restore) would
        otherwise leave the PREVIOUS combination listening alongside the new
        one — a shortcut the user had changed away from kept working.
        """
        mgr = get_hotkey_manager()
        mgr.unregister_all()
        hotkey = get_config().get("overlay_hotkey", "alt+ctrl+s")
        mgr.register(hotkey, self._toggle_overlay)

    def _toggle_overlay(self):
        """Toggle overlay. If a currently-playing game has an unresolved
        cloud-saves notification (shown but not yet answered), re-summon
        exactly that first. Otherwise: if an unknown game is running, show
        add-to-library prompt. If a known game tracking popup is shown,
        close it and open manual overlay.
        """
        if not self._overlay:
            return
        logger.info("Overlay hotkey pressed")
        # Whatever this shows was asked for by the player: it gets the pointer (an automatic notice does not).
        self._overlay.note_user_summon()

        # Ahead of everything else: an unanswered warning that something
        # is putting older saves back. It stays re-summonable for as long as
        # the game is running and the player has not answered it — a
        # warning about saves being overwritten right now outranks a question
        # about where to sync from.
        if self._pending_regression:
            muted = get_config().get("suppressed_ingame_notifs", {})
            for gid in {g.id for g in get_monitor().currently_playing()}:
                pending = self._pending_regression.get(gid)
                # Muted from the notification itself while it was on screen:
                # the pending record predates that choice, so drop it here
                # rather than letting the hotkey resurrect a muted warning.
                if pending and "regression" in muted.get(gid, []):
                    self._pending_regression.pop(gid, None)
                    continue
                entry = get_library().get_by_id(gid) if pending else None
                if entry is None:
                    continue
                backup_id, after_restore = pending
                self._overlay.show_save_reverted(entry.name, gid,
                                                 backup_id, after_restore)
                return

        # Next: an unresolved cloud notification for a game
        # that's currently running. "Unresolved" means the user hasn't yet
        # clicked any of that notification's own buttons (download,
        # decline, or don't-show-again — see the action handlers in
        # _on_overlay_action, which pop this dict entry) — it stays
        # pending indefinitely otherwise, so the hotkey can keep bringing
        # it back for as long as it takes the player to notice and decide.
        if self._pending_cloud_notification:
            playing_ids = {g.id for g in get_monitor().currently_playing()}
            for gid in playing_ids:
                notif_type = self._pending_cloud_notification.get(gid)
                if not notif_type:
                    continue
                entry = get_library().get_by_id(gid)
                if not entry:
                    continue
                if notif_type == "regression":
                    from core.backup import get_backup_manager
                    # Prefers newest TRUSTED, falls back to newest of any
                    # kind — see newest_restore_target's own docstring.
                    _newest_id = get_backup_manager().newest_restore_target(gid)
                    self._overlay.show_save_reverted(entry.name, gid, _newest_id, False)
                elif notif_type == "unbacked":
                    from core.backup import get_backup_manager
                    _newest_id = get_backup_manager().newest_restore_target(gid)
                    self._overlay.show_save_reverted(
                        entry.name, gid, _newest_id, unbacked=True)
                elif notif_type == "no_local":
                    self._overlay.show_cloud_saves_no_local(entry.name, entry.exe_path)
                elif notif_type == "no_local_copies":
                    if not self._pending_cloud_verify.get(entry.exe_path or ""):
                        continue       # the candidates are gone: nothing to pick from
                    self._overlay.show_cloud_saves_no_local_copies(
                        entry.name, entry.exe_path,
                        several=len(self._pending_cloud_verify[entry.exe_path]["folders"]) > 1)
                elif notif_type == "remote_renamed":
                    info = self._pending_remote_rename.get(gid) or {}
                    if not info:
                        continue
                    self._overlay.show_remote_renamed(
                        entry.name, entry.exe_path, info.get("name") or info.get("folder", ""))
                elif notif_type == "different_machine":
                    self._overlay.show_cloud_saves_different_machine(
                        entry.name, entry.exe_path, compare=self._entry_has_live_saves_on_disk(entry))
                elif notif_type == "sync_prompt":
                    self._overlay.show_cloud_saves(entry.name, entry.exe_path, compare=True)
                elif notif_type in ("conflict_diverged", "conflict_unreconciled"):
                    self._overlay.show_cloud_conflict_resolve(
                        entry.name, entry.exe_path,
                        diverged=(notif_type == "conflict_diverged"))
                else:
                    continue
                return

        # Next: an unanswered "is this process really that game?" prompt. Same
        # rule as the cloud prompts above — a decision-required question stays
        # re-summonable until it is actually answered, otherwise dismissing it
        # once would leave the game untracked for the rest of the session with
        # no way to bring the question back.
        if self._pending_unverified:
            (proc_name, game_id), game_name = next(iter(self._pending_unverified.items()))
            self._overlay.show_unverified_match(game_name, proc_name, game_id)
            return

        # Overwrite's "the new location already has its own saves" question —
        # a real decision (rebase onto it vs. leave both alone), so it stays
        # re-summonable the same way, even though leaving it unanswered is
        # itself a safe, valid outcome (see _apply_path_overwrite).
        if self._pending_overwrite_conflict:
            (game_id, new_exe_path), _old_exe = next(iter(self._pending_overwrite_conflict.items()))
            entry = get_library().get_by_id(game_id)
            if entry:
                self._overlay.show_overwrite_saves_conflict(entry.name, game_id, new_exe_path)
                return
            self._pending_overwrite_conflict.pop((game_id, new_exe_path), None)

        # Same question, raised by a carried-save-data copy instead of
        # Overwrite — see _carry_rebased_save_data. Same re-summon rule.
        if self._pending_carry_conflict:
            (game_id, new_exe_path), _conflicts = next(iter(self._pending_carry_conflict.items()))
            entry = get_library().get_by_id(game_id)
            if entry:
                self._overlay.show_overwrite_saves_conflict(
                    entry.name, game_id, new_exe_path, is_data_copy=True)
                return
            self._pending_carry_conflict.pop((game_id, new_exe_path), None)

        # A "this game moved/reinstalled" prompt — advisory only (tracking
        # already proceeded), so lower priority than the decision-required
        # ones above, but still worth bringing back on request.
        if self._pending_path_changed:
            (game_id, new_exe_path), (game_name, alternates) = next(iter(self._pending_path_changed.items()))
            _e = get_library().get_by_id(game_id)
            self._overlay.show_path_changed(
                game_name, game_id, new_exe_path, alternates,
                same_install=bool(_e and self._same_install_as_card(_e, new_exe_path)))
            return

        # An in-game notice on screen (a backup was made, a sync ran) over a game that hides its pointer: the press
        # brings the pointer to THAT notice, to close it or say "don't show again" - it used to swap the notice for
        # the dashboard, and the notice could never be answered. A second press goes on as below.
        if self._overlay.bring_pointer_to_notice():
            return

        # Check if overlay is currently showing a tracking popup for a known game.
        # NOTE: use the module-level get_library — a function-local re-import
        # here would shadow it for the WHOLE method and crash the earlier use
        # in the pending-cloud branch above (UnboundLocalError).
        if self._overlay.isVisible():
            known_game = (get_library().get_by_exe(self._overlay._context_exe)
                          if getattr(self._overlay, '_context_exe', '') else None)
            # (The overlay says itself what it is showing: a tracking notice is one whether or not its program is found in the
            # library by path - it was not, in a real game, and the press then only closed the notice.)
            if known_game or getattr(self._overlay, '_overlay_mode', '') == 'tracking':
                # Known-game tracking popup: close it, then open the manual
                # overlay once the hide has started.
                logger.debug("Overlay hotkey: a tracking notice is up - closing it and opening the manual overlay")
                self._overlay.hide_animated()
                self._overlay._auto_hide_timer.stop()
                self._overlay._auto_hide_ms = 0
                QTimer.singleShot(150, lambda: self._show_manual_forced())
                return
        
        # Check if any currently-running process is an unknown game. Prefer the
        # one actually in the FOREGROUND (the game the user is looking at) over
        # an arbitrary dict-order entry — otherwise a stale unknown-game
        # notification that merely arrived later would hijack the prompt.
        # This path stays alive even when show_overlay_on_unknown is off: that
        # setting silences the live popup and the history queue, not the
        # deliberate "add what I'm looking at" hotkey.
        config = get_config()
        running_unknown = [
            (name, exe) for exe, name in self._pending_unknown.items()
            if exe not in config.get("suppressed_overlay_apps", [])
        ]
        if running_unknown and not get_monitor().currently_playing():
            name, exe = self._pick_foreground_unknown(running_unknown)
            self._overlay.show_game_detected(name, exe)
            return

        # Out of game with PENDING unknown-game detections: the same hotkey
        # serves the queue first — but ONLY while the unknown-process feature
        # is on. With it off, dredging up every silenced detection would be
        # the opposite of what the user asked for.
        from ui.unknown_history import pending_unknown_count
        if (config.get("show_overlay_on_unknown", True)
                and not get_monitor().currently_playing()
                and pending_unknown_count() > 0):
            self._overlay.show_unknown_queue()
            return

        # Default behavior: show manual overlay
        logger.debug("Overlay hotkey: the manual overlay is %s (showing: %r, program %r)",
                     "up - closing it" if self._overlay.isVisible() and self._overlay.windowOpacity() > 0.3 else "opening",
                     getattr(self._overlay, '_overlay_mode', '?'), getattr(self._overlay, '_context_exe', '?'))
        stats = self._overview_page.get_stats_for_overlay()
        self._overlay.show_manual(stats)

    def _pick_foreground_unknown(self, candidates):
        """From the running unknown games, pick the one in the actual foreground
        (what the user is looking at) so the overlay's add prompt targets the
        game in execution — not a later, stale unknown-game notification. Falls
        back to the most recently detected unknown when the foreground can't be
        resolved."""
        fg = self._foreground_exe_path()
        if fg:
            try:
                fg_res = Path(fg).resolve()
                for name, exe in candidates:
                    try:
                        if Path(exe).resolve() == fg_res:
                            return name, exe
                    except (OSError, ValueError):
                        continue
            except (OSError, ValueError):
                pass
        return candidates[-1]   # fallback: most recently detected unknown

    def _foreground_exe_path(self) -> str:
        """Executable path of the current foreground window's process (Windows),
        or '' when unavailable."""
        if platform.system() != "Windows":
            return ""
        try:
            import ctypes
            from ctypes import wintypes
            user32 = ctypes.windll.user32
            hwnd = user32.GetForegroundWindow()
            if not hwnd:
                return ""
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if not pid.value:
                return ""
            import psutil
            return psutil.Process(int(pid.value)).exe() or ""
        except Exception:
            return ""

    def _show_manual_forced(self):
        """Show manual overlay without toggle logic (used after hiding other overlay)."""
        stats = self._overview_page.get_stats_for_overlay()
        # Force show by setting opacity to 0 first to bypass toggle check
        self._overlay.setWindowOpacity(0.0)
        # Ensure timer is reset before showing
        self._overlay._auto_hide_timer.stop()
        self._overlay._auto_hide_ms = 0
        self._overlay.show_manual(stats)

    def _update_hotkey(self, old: str, new: str):
        get_hotkey_manager().update_hotkey(old, new, self._toggle_overlay)

    def _on_theme_changed(self, theme: str):
        """Re-apply inline palette() styles in place after a theme switch (see
        _on_theme_changed_inner). Re-entrancy-guarded."""
        if getattr(self, '_rebuilding_pages', False):
            return
        self._rebuilding_pages = True
        try:
            self._on_theme_changed_inner(theme)
        finally:
            self._rebuilding_pages = False

    def _on_theme_changed_inner(self, theme: str):
        """Re-apply inline (palette-dependent) styles IN PLACE across all pages
        instead of rebuilding their widget trees — so switching light/dark no
        longer freezes on large libraries (the old rebuild recreated one card
        per game). The global QSS re-polish is done by ThemeManager.apply; this
        covers the inline styles the QSS can't reach. Each page exposes
        refresh_styles() (ui.styles.theme.ThemedMixin) which cascades into its
        cards. SettingsPage keeps its own in-place _refresh_styles path and is
        intentionally not in this list.

        Only the page on screen is refreshed now. The others are flagged and
        catch up in _switch_page, on the way in: over 90% of the app's widgets
        belong to pages nobody is looking at, and restyling them all was the
        larger half of what made the switch pause.

        Sidebar chrome (Credits, nav polish, machine id) is ALWAYS refreshed
        here — it used to live inside _refresh_page_styles, which never runs
        when the theme is changed from Settings (that page is not in the
        list below), so Credits kept the previous theme until the next tab
        switch.
        """
        pages = [self._overview_page, self._library_page,
                 self._sync_page, self._backups_page]
        if self._cheats_page is not None:
            pages.append(self._cheats_page)
        for page in pages:
            if not callable(getattr(page, "refresh_styles", None)):
                continue
            if page is not self._stack.currentWidget():
                page._styles_stale = True
                continue
            self._refresh_page_styles(page)
        # Always — independent of which stack page is visible.
        self._refresh_sidebar_chrome()

    def _refresh_page_styles(self, page):
        """Run a page's style cascade and clear its stale flag."""
        page._styles_stale = False
        try:
            page.refresh_styles()
        except Exception:
            logger.debug("Page refresh_styles failed", exc_info=True)

    def _refresh_sidebar_chrome(self):
        """Restyle sidebar pieces that use inline palette() or need a re-polish.

        Called on every theme switch (and not deferred to the next tab change).
        Also refreshes DPI/accessibility width when UI scale changes.
        """
        from ui.helpers import scaled
        if getattr(self, "_sidebar", None) is not None:
            self._sidebar.setFixedWidth(scaled(220, self, min_px=210))

        self._update_sidebar_status()

        for btn in self._nav_buttons:
            btn.style().unpolish(btn)
            btn.style().polish(btn)
            btn.update()
        for btn in (self._cheats_nav_btn,):
            btn.style().unpolish(btn)
            btn.style().polish(btn)
            btn.update()
        for entry in self._shelved_add_entries:
            btn = entry.get("btn")
            if btn is not None:
                btn.style().unpolish(btn)
                btn.style().polish(btn)
                btn.update()
        for notice in (
            getattr(self, "_backup_batch_notice", None),
            getattr(self, "_sync_batch_notice", None),
            getattr(self, "_search_batch_notice", None),
        ):
            if notice is not None:
                try:
                    notice.refresh_styles()
                except RuntimeError:
                    pass
        self._style_credits_btn()
        # Force Qt to drop any cached :hover painting from the previous theme.
        self._credits_btn.style().unpolish(self._credits_btn)
        self._credits_btn.style().polish(self._credits_btn)
        self._credits_btn.update()
        # The friend panel lies beside the sidebar and wears its colours.
        panel = getattr(self, "_p2p_friends_panel", None)
        if panel is not None:
            panel.refresh_styles()
        if self._overlay:
            self._overlay.refresh_styles()

    # ── Save-state regression ────────────────────────────────────────────────

    # Fallback leniency ONLY for the after-restore check when the game is
    # closed (no tracked process to attribute a write to at all): the
    # restore's own write, or the disk finishing flushing a large one, can
    # still be settling a moment after restore_backup() returns. Distinct
    # from BackupManager._PID_TRACKING_LAG_S, which is about a tracked
    # process's OWN writes — there is no process here to track.
    _POST_RESTORE_SETTLE_S = 15.0

    def _check_save_regression(self, game_id: str, after_restore: bool = False):
        """Compare the current save state against this game's backup
        history: has something put an older state back, or is the current
        state something this game's history has never seen at all?

        Runs at game launch and again just after a restore — the two moments
        a launcher's own cloud sync gets a chance to overwrite what is on
        disk. Never on a timer: the check is per-game and event-driven on
        purpose, so a hundred games in the library cost nothing. Nothing
        else runs this proactively (no startup-wide scan, no idle sweep):
        nothing automatically creates a fresh backup for a game that isn't
        being played, so a divergence that happens while SaveSync sits idle
        just waits, undisturbed, for this same check to catch it the moment
        that game is next launched — discovering it sooner would not have
        protected anything that was not already safe in the meantime.

        Concurrent calls for the same game (e.g. false-positive exit then
        auto re-launch while the first scan is still on disk) coalesce: one
        worker runs, later intents are rearmed and replayed on the GUI thread
        when it finishes — same idiom as watcher.py / backups_page download.
        """
        entry = get_library().get_by_id(game_id)
        if entry is None or not entry.save_paths:
            return
        if not after_restore:
            self._regression_warned.discard(game_id)   # a launch is a new episode
            self._pending_regression.pop(game_id, None)
        if game_id in self._regression_warned:
            return

        with self._regression_check_lock:
            if game_id in self._regression_checking:
                # Keep the latest after_restore intent; do not drop a genuine
                # new-session reset that arrived while a prior scan was flying.
                self._regression_rearm[game_id] = after_restore
                return
            self._regression_checking.add(game_id)

        from core.backup import get_backup_manager
        # The tracked process's own start time, when there is one (launch,
        # or a restore that ran while the game happened to be up) — lets
        # detect_regression tell a write the game itself just made (opening
        # rewrites RPG Maker's settings file, say) apart from one that was
        # already sitting there before this session existed. When nothing
        # is tracked (a restore with the game closed), fall back to a short
        # settle window here — detect_regression itself applies no fallback,
        # a strict 0 means a strict, literal comparison.
        _since = get_monitor().tracked_process_start_time(game_id)
        if not _since and after_restore:
            import time as _time
            _since = _time.time() - self._POST_RESTORE_SETTLE_S

        def _run():
            try:
                mgr = get_backup_manager()
                expected = (mgr.get_last_restored_backup_id(game_id)
                           or self._last_restored.get(game_id, ""))
                older, unbacked = mgr.detect_regression(
                    game_id, list(entry.save_paths),
                    expected_backup_id=expected,
                    changes_explained_since=_since)
                if older is not None:
                    # Prefers newest TRUSTED — a restore's own pre-restore
                    # safety copy (filed provisional when it's racing
                    # exactly this check — see restore_backup's
                    # safety_provisional) makes a misleading "Force the
                    # restore" default otherwise — but falls back to
                    # newest of any kind rather than leaving nothing to
                    # target. See newest_restore_target.
                    newest = mgr.newest_restore_target(game_id)
                    self.save_regression_found.emit(game_id, newest, after_restore)
                # unbacked is intentionally ignored here — this call only
                # ever runs with after_restore=True now (launch-time
                # detection moved into _on_cloud_check_result, see
                # _start_tracking_after_cloud_check), and right after a
                # SaveSync-initiated restore is not the moment to raise
                # "unbacked" anyway: the whole point of that check was
                # landing on a KNOWN state.
            except Exception as e:
                logger.debug(f"Save regression check failed for {game_id}: {e}")
            finally:
                with self._regression_check_lock:
                    self._regression_checking.discard(game_id)
                    rearm = self._regression_rearm.pop(game_id, None)
                if rearm is not None:
                    # Marshal back to the GUI thread (same as
                    # backups_page._download_then_restore).
                    QTimer.singleShot(
                        0,
                        lambda gid=game_id, ar=rearm:
                            self._check_save_regression(gid, ar))

        threading.Thread(target=_run, daemon=True).start()

    @Slot(str, str, bool)
    def _on_save_regression(self, game_id: str, newest_backup_id: str,
                            after_restore: bool):
        entry = get_library().get_by_id(game_id)
        if entry is None or self._overlay is None:
            return
        if game_id in self._regression_warned:
            return
        # "Don't show again" is per game, like every other in-game notification.
        # Checked here rather than in the overlay so a muted game never even
        # becomes a pending warning the hotkey could bring back.
        if "regression" in get_config().get(
                "suppressed_ingame_notifs", {}).get(game_id, []):
            return
        self._regression_warned.add(game_id)
        self._pending_regression[game_id] = (newest_backup_id, after_restore)
        logger.warning(f"Save state for '{entry.name}' regressed"
                       + (" right after a restore" if after_restore else ""))
        self._overlay.show_save_reverted(entry.name, game_id,
                                         newest_backup_id, after_restore)

    def _restore_after_regression(self, game_id: str, backup_id: str, freeze: bool):
        """Put the newest backup back, optionally with the game frozen.

        Freezing is what wins the race against a launcher that re-syncs the
        moment it sees the files change: the game cannot write (nor can its
        in-process sync), so the files stay as they were written.
        """
        if not backup_id:
            return
        from core.backup import get_backup_manager
        import threading

        pid = self._find_game_pid(game_id) if freeze else 0
        self._regression_warned.discard(game_id)
        self._status_bar.showMessage(t("backup.restoring"), 0)

        def _run():
            try:
                mgr = get_backup_manager()
                # Whatever this overwrites is exactly the state the player
                # chose to restore past (a regression, or content nothing
                # ever confirmed) — its own pre-restore safety copy is filed
                # temporary, not real history, for the same reason nothing
                # else about it is trusted automatically. Still a real zip,
                # still restorable, if that turns out to be the wrong call.
                mgr.restore_backup(backup_id, freeze_pid=pid, lib_game_id=game_id,
                                   safety_provisional=True)
                self._last_restored[game_id] = backup_id
                mgr.mark_last_restored(game_id, backup_id)
            except Exception as e:
                logger.error(f"Forced restore failed for {game_id}: {e}")

        threading.Thread(target=_run, daemon=True).start()

    # ── Periodic backup integrity check ──────────────────────────────────────

    # Deliberately late and slow: the check is a safety net, not something the
    # user is waiting on. Starting it minutes after launch keeps it clear of
    # the startup burst, and re-checking the due date hourly means a machine
    # left running for days still runs it on time without a long-lived timer
    # that has to survive suspend.
    _VERIFY_FIRST_DELAY_MS = 5 * 60 * 1000
    _VERIFY_RECHECK_MS = 60 * 60 * 1000

    def _setup_backup_verify(self):
        self._verify_timer = QTimer(self)
        self._verify_timer.setInterval(self._VERIFY_RECHECK_MS)
        self._verify_timer.timeout.connect(self._maybe_run_backup_verify)
        self._verify_timer.start()
        QTimer.singleShot(self._VERIFY_FIRST_DELAY_MS, self._maybe_run_backup_verify)
        self._verify_thread = None
        # Backup retention (this game's own history, and P2P archives) AND
        # the save editor's own kept-copies age-out both ride this same
        # hourly clock now — see _maybe_run_backup_retention_sweep's own
        # docstring for why a save/game that nobody revisits still needs
        # this rather than only pruning when something happens to sync or
        # get edited again.
        self._verify_timer.timeout.connect(self._maybe_run_backup_retention_sweep)
        QTimer.singleShot(self._VERIFY_FIRST_DELAY_MS,
                          self._maybe_run_backup_retention_sweep)

    def _setup_startup_self_checks(self):
        """In-app regression guards (no shipped ``tests/`` suite).

        Same delay pattern as backup verify: a few minutes after launch, off
        the GUI thread; failures use status bar + tray.
        """
        self.self_check_failed.connect(self._on_self_check_failed)
        self.self_check_progress.connect(self._on_self_check_progress)
        self.self_check_done.connect(self._on_self_check_done)
        # No timer of its own: there is ONE integrity schedule, driven by the
        # hourly clock _setup_backup_verify starts (first look a few minutes
        # after launch) — see _maybe_run_integrity_sweep.

    def _integrity_last_run(self) -> float:
        """Epoch seconds of the last completed integrity sweep, from whichever
        of the two stamps is newer. There used to be two schedules — the
        self-checks' (``last_self_check``) and a verify-only one
        (``backup_verify_last``) — each with its own stamp and each opening
        every archive; a run of one never counted for the other, so the same
        work came round twice on different days."""
        cfg = get_config()
        last = 0.0
        try:
            last = float(cfg.get("last_self_check", 0) or 0)
        except (TypeError, ValueError):
            last = 0.0
        iso = cfg.get("backup_verify_last", "") or ""
        if iso:
            try:
                from datetime import datetime, timezone
                dt = datetime.fromisoformat(iso)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)   # written with utcnow()
                last = max(last, dt.timestamp())
            except (ValueError, TypeError, OverflowError):
                pass       # unreadable stamp — the other one decides
        return last

    def _maybe_run_integrity_sweep(self):
        """Run the integrity checks if they are enabled and due — the ONE
        scheduled sweep (the hourly timer asks; a few minutes after launch is
        the first look).

        Skipped while a game is running (pure reading, but it competes with
        the in-game backups for disk, and nothing is lost by waiting an hour)
        and while another run is in flight.

        Backups already verified "ok" within the schedule's own interval are
        not opened again. Without that, whatever made a sweep due — the
        interval elapsing, a restart before a run had been stamped, a stamp
        that went back — re-read every zip of the library, when most of them
        had been checked days ago: the same data, checked again for nothing.
        """
        cfg = get_config()
        if not (cfg.get("self_checks", True) or cfg.get("backup_verify_enabled", True)):
            logger.debug("Integrity checks disabled in settings, skipping")
            return
        if get_monitor().currently_playing():
            logger.debug("Integrity checks postponed — a game is running")
            return
        from core.self_checks import run_checks, CHECK_IDS, is_running
        if is_running():
            return

        # Same reading the Settings page shows: the larger of the two cadences
        # it keeps in step.
        frequency_days = max(int(cfg.get("self_checks_frequency", 7) or 7),
                             int(cfg.get("backup_verify_interval_days", 7) or 7), 1)
        current_time = time.time()
        seconds_per_day = 86400
        min_seconds = frequency_days * seconds_per_day
        last_check = self._integrity_last_run()
        elapsed = current_time - last_check
        if last_check and elapsed < 0:
            # The clock moved back (a timezone fix, an NTP correction, a
            # restored image). A stamp in the future would otherwise hold
            # the checks off until real time caught up with it.
            logger.info("Last integrity run is in the future — running now")
            elapsed = min_seconds
        if elapsed < min_seconds:
            remaining = int(min_seconds - elapsed)
            # Whole days truncate to "0 days" for anything under 24 hours,
            # which reads as "due now" on a line that is explaining why
            # nothing ran. Report the unit that actually has a number in it.
            if remaining >= seconds_per_day:
                due_in = f"{remaining // seconds_per_day}d"
            elif remaining >= 3600:
                due_in = f"{remaining // 3600}h"
            else:
                due_in = f"{max(1, remaining // 60)}m"
            # The hourly clock asks constantly; say why nothing ran once.
            if not getattr(self, "_integrity_not_due_logged", False):
                self._integrity_not_due_logged = True
                logger.info("Self-checks not due yet — next run in %s "
                            "(every %d day(s))", due_in, frequency_days)
            return
        self._integrity_not_due_logged = False

        # Same list the Backups page's button runs — see core.self_checks.
        # Surface the sweep in the sidebar like Backup/Sync Tutti. The
        # callbacks run on the worker thread — the Qt signals marshal them
        # back to the GUI thread.
        self._verify_batch_notice.begin(t("batch.verify_label"), len(CHECK_IDS))
        self._offer_checks_cancel()

        def _progress(check_id: str, index: int, total: int):
            self.self_check_progress.emit(check_id, index, total)

        def _fail(check_id: str, detail: str):
            # A bad archive is reported once, from the result below, with the
            # counts and the wording the verify sweep always used ("N of M
            # backups unhealthy") — not also as a bare check id here.
            if check_id == "backup_archives":
                return
            self.self_check_failed.emit(check_id, detail)

        def _on_complete(result):
            # One stamp, both keys, written to disk now: a debounced write that
            # never lands (the app closed, or was replaced by an upgrade, right
            # after the run) is exactly a schedule that "forgot" it had run.
            try:
                from datetime import datetime
                cfg_ = get_config()
                cfg_.set("last_self_check", int(time.time()))
                cfg_.set("backup_verify_last", datetime.utcnow().isoformat())
                cfg_.save()
                logger.info("Self-checks completed, updated last check time")
            except Exception as e:
                logger.warning(f"Failed to update last self-check time: {e}")
            if getattr(result, "archives_bad", 0):
                self.backup_verify_problems.emit(
                    result.archives_bad, getattr(result, "archives_total", 0))
            self.self_check_done.emit()

        # The scheduled sweep reuses an "ok" verdict newer than its own
        # interval (never less than 12 h) instead of re-opening every archive;
        # the manual button passes 0 because a user who clicked it is asking
        # for a fresh answer.
        started = run_checks(
            on_failure=_fail, on_done=_on_complete, on_progress=_progress,
            skip_recent_hours=max(12.0, frequency_days * 24.0))
        if not started:
            self._verify_batch_notice.finish(t("batch.verify_done"), hide_after_ms=500)

    @Slot(str, int, int)
    def _on_self_check_progress(self, check_id: str, index: int, total: int):
        names = {
            "config_history_restore": t("batch.verify_snapshot"),
            "backup_index": t("batch.verify_index"),
            "backup_index_zips": t("batch.verify_index"),
            "backup_archives": t("batch.verify_label"),
            "archive_rebackup": t("batch.backup_label"),
            "settings_integrity": t("batch.verify_settings"),
            "icon_cache": t("batch.verify_icons"),
        }
        self._verify_batch_notice.update_progress(
            index, max(total, 1), names.get(check_id, check_id))

    @Slot()
    def _on_self_check_done(self):
        self._verify_batch_notice.finish(t("batch.verify_done"), hide_after_ms=4000)

    def _offer_checks_cancel(self):
        """Put a Cancel on the integrity-checks notice, after 30 s.

        The notice already knew how to do this — set_cancel's own
        min_seconds default is 30 — but nothing in the sidebar ever called
        it, so the one sweep that can run over hundreds of archives was the
        one the user could not stop. Thirty seconds is the same threshold the
        please-wait sheet uses before offering to call work off, so the two
        surfaces behave alike.
        """
        from core.self_checks import request_cancel
        # common.cancel ("Annulla"), not cancel_search ("Interrompi la
        # ricerca") — this sweep is not a search.
        self._verify_batch_notice.set_cancel(
            t("common.cancel"), request_cancel, min_seconds=30)

    @Slot(int)
    def _on_verify_batch_started(self, total: int):
        # Manual run from the Backups page — same list, same sweep, so the
        # same way out of it as the scheduled one.
        self._verify_batch_notice.begin(t("batch.verify_label"), total)
        self._offer_checks_cancel()

    @Slot(int, int, str)
    def _on_verify_batch_progress(self, done: int, total: int, name: str):
        self._verify_batch_notice.update_progress(done, total, name)

    @Slot(str)
    def _on_verify_batch_finished(self, msg: str):
        self._verify_batch_notice.finish(msg, hide_after_ms=4000)
        from ui.helpers import trim_process_memory
        QTimer.singleShot(400, trim_process_memory)

    @Slot(str, str)
    def _on_self_check_failed(self, check_id: str, detail: str):
        msg = t("self_checks.failed", check=check_id)
        if detail:
            msg = f"{msg} ({detail[:80]})"
        self._status_bar.showMessage(msg, 20000)
        try:
            if self._tray is not None:
                self._tray.showMessage(
                    t("app.name"),
                    t("self_checks.failed", check=check_id),
                    self._tray.icon(), 10000)
        except Exception:
            logger.debug("Could not raise a tray notice for self-check",
                         exc_info=True)

    # ── Keeping SaveSync's own working files in place ────────────────────────
    #
    # A cleaning tool can remove files SaveSync made or unpacked for itself while it runs
    # (the folders under its data directory, what the packaged program unpacked at start).
    # Most are read once and trusted, so nothing noticed: features that broke until a
    # restart. See ui.data_guard.
    #
    # There is no timer: a look is asked for (ui.data_guard.request) when the window comes back
    # from the tray or from minimised, when an Add/Edit panel opens, and - at most every ten
    # minutes - when the pointer goes onto a game card. It runs on a worker thread.

    def _setup_data_guard(self):
        from ui import data_guard
        data_guard.remember_bundle()
        self._bundle_warned = False
        self._data_guard_busy = False
        self._data_guard_done.connect(self._on_data_guard_done)
        data_guard.set_requester(self._start_data_guard_look)

    def _start_data_guard_look(self, reason: str):
        if self._data_guard_busy:
            return
        self._data_guard_busy = True
        threading.Thread(target=self._data_guard_work, name="data-guard", daemon=True).start()

    def _data_guard_work(self):
        gone = []
        try:
            from ui import data_guard
            gone = data_guard.look()
        except Exception:
            logger.debug("Data guard look failed", exc_info=True)
        try:
            self._data_guard_done.emit(gone)
        except RuntimeError:
            pass                    # (the window is gone)

    def _on_data_guard_done(self, gone):
        self._data_guard_busy = False
        try:
            if gone and not self._bundle_warned:
                # Said once: it cannot be put back from inside the running program, and a
                # message at every look would only be noise. Better now than as a feature
                # that fails at some later time.
                self._bundle_warned = True
                logger.warning(f"Program files unpacked at start are gone: {', '.join(gone)}")
                msg = t("main.bundle_damaged")
                self._status_bar.showMessage(msg, 60000)
                if self._tray is not None:
                    self._tray.showMessage(t("app.name"), msg, self._tray.icon(), 10000)
        except Exception:
            logger.debug("Data guard run failed", exc_info=True)

    def _setup_auto_export_config(self):
        """Keep the configuration on the sync provider in step with the library and the settings: it is
        pushed when they CHANGE (a few seconds after the last change), never on a timer. The hourly look
        only retries what could not go out (a game was running, the provider was offline)."""
        self._auto_export_timer = QTimer(self)
        self._auto_export_timer.setInterval(self._VERIFY_RECHECK_MS)
        self._auto_export_timer.timeout.connect(self._maybe_run_auto_export_config)
        self._auto_export_timer.start()
        QTimer.singleShot(self._VERIFY_FIRST_DELAY_MS,
                          self._maybe_run_auto_export_config)
        self._auto_export_thread = None
        self._config_dialog_open = False
        self._config_snoozed: dict = {}         # kind -> (what was found, when): "not now"
        self._config_held_games: set = set()    # games whose sync waited for the answer
        self.config_conflict.connect(self._show_config_conflict)
        get_orchestrator().config_held.connect(lambda gid, pre: self.config_conflict.emit(pre, "sync", gid))
        get_orchestrator().sync_finished.connect(self._config_sync_point)
        lib = get_library()
        lib.game_added.connect(lambda *_: self._export_config_soon())
        lib.game_removed.connect(lambda *_: self._export_config_soon())
        lib.game_updated.connect(lambda *_: self._export_config_soon())
        # The Library's folders go up too when only they changed (a folder made, coloured or deleted with no game in
        # it touches no game): the other PC takes the same change (core.folder_tree).
        get_config().config_changed.connect(self._on_folders_config_changed)
        # A game's card beside its saves (core.archive_games) follows what the library says of it - written only
        # when it changed - so that it is there, and current, whenever the game leaves the library. Every card
        # is brought up to date once after startup (games added before the cards existed get theirs).
        lib.game_added.connect(self._store_game_card)
        lib.game_updated.connect(self._store_game_card)
        QTimer.singleShot(20000, self._store_all_game_cards)

    def _store_game_card(self, entry) -> None:
        try:
            from core.archive_games import store_entry
            store_entry(entry)
        except Exception:
            logger.debug("Game card not stored", exc_info=True)

    def _store_all_game_cards(self) -> None:
        try:
            from core.archive_games import store_library
            store_library()
        except Exception:
            logger.warning("Game cards could not be brought up to date", exc_info=True)

    def _maybe_run_auto_export_config(self, force: bool = False, look: bool = False, pull_only: bool = False):
        """Keep the configuration on the sync provider in step: look at what is there (core.config_sync.preflight)
        and, if the library or the settings changed since the last push, push - unless the file is not the one
        this PC last wrote or read: then nothing is uploaded until the player has decided.

        With the switch on, this runs on every change and as a sync point (*look*: after a game's sync the file is
        looked at even when this PC has nothing to push, which is how it hears of the other PC's changes). With it
        off, nothing runs by itself: the configuration goes up only as the outcome of a conflict the player has just
        answered (*force*), and a download of saves only LOOKS (*pull_only*: never uploads)."""
        cfg = get_config()
        if not (force or pull_only or cfg.get("auto_export_config_enabled", True)):
            return
        if self._auto_export_thread is not None and self._auto_export_thread.is_alive():
            return
        if get_monitor().currently_playing():
            logger.debug("Auto config export postponed - a game is running")
            return
        from core.config_sync import is_push_due
        due = (not pull_only) and is_push_due()
        if not (due or look or pull_only):
            return
        # Titles only another PC has are no conflict: with the switch on, and once this PC has read or written the file
        # (the first meeting with an existing configuration is asked about), the file is taken in without a question -
        # never adding those titles to this library (core.config_sync.import_library).
        auto_on = bool(cfg.get("auto_export_config_enabled", True))
        quiet = auto_on and bool(cfg.get("last_cloud_config_hash", ""))

        import threading
        from datetime import datetime

        def _run():
            try:
                from sync import get_orchestrator
                orch = get_orchestrator()
                if not orch.is_online() or not orch.provider:
                    logger.debug("Auto config export postponed - provider offline")
                    return
                from core import config_sync
                from core.config_transfer import upload_config_to_cloud, save_config_snapshot
                provider = orch.provider
                pre = config_sync.preflight(provider, fresh=due)
                if pre.kind == "unavailable":
                    logger.info(f"Config sync postponed: the file on the provider could not be looked at ({pre.detail})")
                    return
                if not due and pre.kind in ("shrunk", "unreadable"):
                    return      # (nothing to write, so nothing to ask: those questions are about overwriting)
                if pre.kind == "details":
                    # Details of games both libraries have: with the switch on they are taken in without a question
                    # (missing ones filled, differing ones flagged on the card); off, nothing comes in by itself.
                    if auto_on:
                        self.config_conflict.emit(pre, "auto-import", "")
                        return
                    from core.config_transfer import mark_cloud_config_imported
                    mark_cloud_config_imported(pre.remote_meta)
                    pre.kind = "clear"
                if pre.kind == "foreign" and not pre.merges:
                    # titles the other PC added, and no merge: no conflict
                    if quiet:
                        self.config_conflict.emit(pre, "auto-import", "")
                    elif not pull_only:
                        self.config_conflict.emit(pre, "push", "")      # (the first meeting with an existing configuration)
                    return
                if pre.kind != "clear":
                    logger.info(f"Config sync held: {pre.kind}")
                    self.config_conflict.emit(pre, "push", "")
                    return
                if not due:
                    return
                result = upload_config_to_cloud(provider, skip_if_unchanged=True)
                if result is True:
                    save_config_snapshot("auto_upload")
                    get_config().set("auto_export_config_last", datetime.utcnow().isoformat())
                    logger.info("Config pushed to the cloud")
                elif result is None:
                    config_sync.note_pushed(provider)
                    logger.info("Config push skipped - unchanged")
                else:
                    logger.warning("Config push failed")
            except Exception as e:
                logger.debug(f"Config sync error: {e}")

        self._auto_export_thread = threading.Thread(target=_run, daemon=True)
        self._auto_export_thread.start()

    # The wait after a game's sync before the configuration is looked at: a sync of everything is one look.
    _CONFIG_POINT_MS = 5000

    def _config_sync_point(self, game_id: str = "", result=None):
        """A game's sync has finished: a point where the configuration is kept in step too. With the switch on,
        every one is (the file is looked at, and pushed if something changed); with it off, only a download of saves
        is - on request - and it only looks. A sync that failed, was let go, or is still waiting is not."""
        if result is not None and (not getattr(result, "success", False) or getattr(result, "config_declined", False)):
            return
        on = bool(get_config().get("auto_export_config_enabled", True))
        download = getattr(result, "direction", "") == "down"
        if not (on or download):
            return
        timer = getattr(self, "_config_point_timer", None)
        if timer is None:
            timer = self._config_point_timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(self._config_point_run)
        timer.start(self._CONFIG_POINT_MS)

    def _config_point_run(self):
        """Switch on: look, and push what changed. Off (a download of saves got us here): only look."""
        if get_config().get("auto_export_config_enabled", True):
            self._maybe_run_auto_export_config(look=True)
        else:
            self._maybe_run_auto_export_config(pull_only=True)

    # ── When the configuration on the provider is not the one this PC last read ──

    _CONFIG_SNOOZE_S = 600

    def _show_config_conflict(self, pre, source: str, game_id: str = ""):
        """Ask what to do (see ui.dialogs.config_conflict_dialog), on the GUI thread. *game_id*: a sync of that
        game - a download of its saves included - is waiting in the orchestrator for the answer (config_held).
        A game is never interrupted: while one is running, or after "not now", the waiting sync is dropped
        (the question comes back at the next sync) and the status bar says so."""
        import time
        if source == "auto-import":
            self._auto_import_library(pre)
            return
        if self._config_dialog_open:
            if game_id:
                self._config_held_games.add(game_id)        # (it is answered with the question that is open)
            return
        key = pre.fingerprint or pre.kind
        snoozed = self._config_snoozed.get(pre.kind)
        postponed = bool(snoozed and snoozed[0] == key and time.monotonic() - snoozed[1] < self._CONFIG_SNOOZE_S)
        playing = bool(get_monitor().currently_playing())
        if postponed or playing:
            if game_id:
                get_orchestrator().release_held(game_id, run=False)
            if playing:
                self._status_bar.showMessage(t("sync.config_differs", game=""), 8000)
            return
        if game_id:
            self._config_held_games.add(game_id)
        self._config_dialog_open = True
        try:
            from ui.dialogs.config_conflict_dialog import ConfigConflictDialog
            dlg = ConfigConflictDialog(pre, self)
            dlg.exec()
            choice, pairs = dlg.choice, dlg.merge_pairs
        finally:
            self._config_dialog_open = False
        self._resolve_config_conflict(pre, choice, pairs, key)

    def _auto_import_library(self, pre):
        """The other PC's library has titles this one lacks and made no merge: no question. Nothing is added to this
        library (core.config_sync.import_library): the details of the games it shares are joined, the cards of the
        ones Not installed here are brought up to date - and what is due goes up afterwards."""
        from core import config_sync
        summary = config_sync.import_library(pre, [])
        self._after_library_import(pre, summary)
        if summary.get("details_new"):
            self._status_bar.showMessage(t("config_sync.status_details", machine=pre.machine_name or "?",
                                           count=len(summary["details_new"])), 8000)
        elif summary.get("cards_updated"):
            self._status_bar.showMessage(t("config_sync.status_synced", machine=pre.machine_name or "?",
                                           updated=summary["cards_updated"]), 8000)
        QTimer.singleShot(500, lambda: self._maybe_run_auto_export_config(look=True))

    def _after_library_import(self, pre, summary: dict) -> None:
        """What an import from another PC changed that the Library shows: the Not installed cards it brought up to
        date, and the cards whose "values not in sync" notice came, changed or went (recorded after the import had
        already refreshed them)."""
        # (the other PC's folders, when they changed these: the Library page hears it from the configuration itself)
        if summary.get("cards_updated"):
            self._library_page.refresh_archived()
        for gid in summary.get("details_changed") or []:
            self._library_page.refresh_game_status(gid)

    def _resolve_config_conflict(self, pre, choice: str, pairs: list, key: str = ""):
        import time
        from core import config_sync
        orch = get_orchestrator()
        held = list(self._config_held_games)
        self._config_held_games.clear()
        if choice == "later":
            self._config_snoozed[pre.kind] = (key, time.monotonic())
            for gid in held:
                orch.release_held(gid, run=False)
            return
        ids = set()
        if choice == "import":
            summary = config_sync.import_library(pre, pairs)
            self._status_bar.showMessage(t("config_sync.status_imported", machine=pre.machine_name or "?",
                                           updated=summary.get("cards_updated", 0),
                                           merged=len(summary.get("merged", []))), 10000)
            self._after_library_import(pre, summary)
            if summary.get("merge_skipped"):
                information_window_modal(self, t("app.name"), t("config_sync.merge_skipped"))
            for m in pre.merges:
                ids.update((m["keep_id"], m["absorb_id"]))
        elif choice == "separate":
            res = config_sync.keep_separate(pre)
            self._status_bar.showMessage(t("config_sync.status_separate"), 10000)
            ids.update(res.get("forked", {}))
        elif choice == "overwrite":
            self._overwrite_cloud_config()
            self._status_bar.showMessage(t("config_sync.status_overwritten"), 8000)
        self._config_snoozed.pop(pre.kind, None)
        QTimer.singleShot(500, lambda: self._maybe_run_auto_export_config(force=True))
        # What waited goes on as it was asked (a download stays a download, and restores afterwards), with the game as
        # it is now. Keeping the library apart does not take the other PC's saves: a download that waited is dropped.
        for gid in held:
            orch.release_held(gid, run=True, skip_downloads=(choice == "separate"))
        for gid in ids - set(held):
            if get_library().get_by_id(gid) is not None:
                self._sync_game(gid)

    def _overwrite_cloud_config(self):
        """The player chose to replace what is on the provider with this PC's configuration."""
        import threading

        def _run():
            try:
                from sync import get_orchestrator
                orch = get_orchestrator()
                if orch.is_online() and orch.provider:
                    from core.config_transfer import upload_config_to_cloud
                    upload_config_to_cloud(orch.provider, skip_if_unchanged=False)
            except Exception as e:
                logger.debug(f"Config overwrite error: {e}")

        threading.Thread(target=_run, daemon=True).start()

    # ── GitHub Releases check ─────────────────────────────────────────────────

    # Same late/hourly pattern as backup verify. The interval itself lives in
    # config with jitter (~12 h ± 2 h); this timer only asks "is it due?".
    _UPDATE_RECHECK_MS = 60 * 60 * 1000

    def _setup_update_check(self):
        self._update_check_thread = None
        self._update_dialog_open = False
        self.update_available.connect(self._on_update_available)
        self._update_timer = QTimer(self)
        self._update_timer.setInterval(self._UPDATE_RECHECK_MS)
        self._update_timer.timeout.connect(self._maybe_check_for_updates)
        self._update_timer.start()
        from core.update_check import first_delay_ms
        QTimer.singleShot(first_delay_ms(), self._maybe_check_for_updates)

    def _maybe_check_for_updates(self):
        """Poll GitHub Releases when enabled and the jittered interval is due."""
        from core.update_check import (
            fetch_latest_release, is_check_due, mark_check_attempted,
            should_notify,
        )
        cfg = get_config()
        if not cfg.get("check_for_updates", True):
            return
        if self._update_check_thread is not None and self._update_check_thread.is_alive():
            return
        if not is_check_due(cfg):
            return
        if self._update_dialog_open:
            return

        import threading

        def _run():
            try:
                info = fetch_latest_release()
                mark_check_attempted(get_config())
                if info is None:
                    return
                if should_notify(info, get_config()):
                    self.update_available.emit(info)
            except Exception as e:
                logger.debug(f"Update check failed: {e}")
                try:
                    mark_check_attempted(get_config())
                except Exception:
                    pass

        self._update_check_thread = threading.Thread(target=_run, daemon=True)
        self._update_check_thread.start()

    @Slot(object)
    def _on_update_available(self, info):
        if self._update_dialog_open or info is None:
            return
        from core.update_check import mark_notified
        from ui.dialogs.update_dialog import UpdateAvailableDialog

        self._update_dialog_open = True
        try:
            dlg = UpdateAvailableDialog(info, self)
            dlg.exec()
            mark_notified(get_config(), info.version)
        except Exception as e:
            logger.debug(f"Update dialog failed: {e}")
        finally:
            self._update_dialog_open = False

    def _maybe_run_backup_verify(self):
        """Timer slot kept under its old name. The verify-only sweep that used
        to run here is part of the integrity checks now — one schedule, one
        stamp (see _maybe_run_integrity_sweep)."""
        self._maybe_run_integrity_sweep()

    def _maybe_run_backup_retention_sweep(self):
        """Expire backups whose ``planned_deletion`` has passed, across
        EVERY game with backups — not just whichever one next happens to
        sync. Also runs the save editor's own kept-copies pruning
        (``core.save_editor.prune_all`` — count/age policy from
        ``save_edit_copies``/``save_edit_copy_days``) on this same clock,
        for the same reason: a save nobody reopens should still age out
        rather than only when it's next edited.

        ``core.backup.BackupManager._enforce_limits`` (max_local_backups /
        backup_retention_days / min_kept_backups) only ever ran as a side
        effect of that same game's own create_backup — a game that sits
        unplayed kept every backup, however old, until the next time it
        DID get played, at which point everything past the retention
        window expired in one sweep, all at once. That read as backups
        vanishing with no warning right when the game was played again,
        not as gradual, expected housekeeping — reported directly, this
        is the fix.

        Deliberately NOT "re-run _enforce_limits for every game": that
        recomputes the sort + protected/unprotected split from scratch
        per game, every time, for a library that might hold hundreds of
        games' history. ``planned_deletion`` (see that field on
        ``BackupEntry``) already carries the answer, computed once by
        ``_enforce_limits`` at the one moment it's cheap — when THAT
        game's own backup set just changed — so this only needs a flat
        scan of the index for a date in the past, deleting directly.
        Games that don't have that stamp yet (backups from before this
        existed, or one this sweep hasn't reached before) fall back to
        the full per-game computation once, to backfill it; every run
        after that for the same game is the cheap path. Skipped while
        any game is running, same as the integrity sweep — this is
        background housekeeping, never worth competing with actual
        gameplay for disk.
        """
        cfg = get_config()
        if not cfg.get("backup_retention_sweep_enabled", True):
            return
        if getattr(self, "_retention_sweep_thread", None) is not None \
                and self._retention_sweep_thread.is_alive():
            return
        if get_monitor().currently_playing():
            logger.debug("Backup retention sweep postponed — a game is running")
            return

        days = max(1, int(cfg.get("backup_retention_sweep_interval_days", 1)))
        last = cfg.get("backup_retention_sweep_last", "") or ""
        if last:
            try:
                from datetime import datetime, timedelta
                if datetime.utcnow() - datetime.fromisoformat(last) < timedelta(days=days):
                    return
            except (ValueError, TypeError):
                pass        # unreadable stamp — treat as never run

        import threading
        from datetime import datetime

        def _run():
            try:
                from core.save_editor import prune_all
                prune_all()
            except Exception as e:      # never let this block backup retention below
                logger.debug(f"Could not clear old save-editor copies: {e}")

            from core.backup import get_backup_manager
            mgr = get_backup_manager()
            all_backups = mgr.get_all_backups()
            if not all_backups:
                return
            now = datetime.utcnow()
            expired_ids = []
            has_unstamped = False
            for b in all_backups:
                if not b.planned_deletion:
                    has_unstamped = True
                    continue
                try:
                    if datetime.fromisoformat(b.planned_deletion) <= now:
                        expired_ids.append(b.backup_id)
                except (ValueError, TypeError):
                    has_unstamped = True
            backfilled = 0
            try:
                for bid in expired_ids:
                    mgr.delete_backup(bid)
                # Same repair BackupManager.repair_legacy_backups does (see
                # backfill_planned_deletion's own docstring) — reused here
                # rather than duplicated so "what counts as unstamped"
                # stays defined in exactly one place.
                if has_unstamped:
                    backfilled = mgr.backfill_planned_deletion()
            except Exception as e:
                logger.debug(f"Scheduled retention sweep failed: {e}")
                return
            get_config().set("backup_retention_sweep_last", now.isoformat())
            logger.info(
                f"Scheduled backup retention sweep: {len(expired_ids)} expired, "
                f"{backfilled} game(s) backfilled, "
                f"{len(all_backups) - len(expired_ids)} already current"
            )

        self._retention_sweep_thread = threading.Thread(target=_run, daemon=True)
        self._retention_sweep_thread.start()

    @Slot(int, int)
    def _on_backup_verify_problems(self, bad: int, total: int):
        """Surface a failed sweep where the user will see it."""
        msg = t("backups.verify_result_bad", bad=bad, total=total)
        self._status_bar.showMessage(msg, 15000)
        try:
            if self._tray is not None:
                self._tray.showMessage(t("app.name"), msg,
                                       self._tray.icon(), 10000)
        except Exception:
            logger.debug("Could not raise a tray notice for the verify result",
                         exc_info=True)

    @Slot(str)
    def _on_index_validation_failed(self, detail: str):
        """Startup index check could not finish — same surface as verify problems."""
        msg = t("backups.index_validate_failed")
        if detail:
            msg = f"{msg} ({detail[:80]})"
        self._status_bar.showMessage(msg, 20000)
        try:
            if self._tray is not None:
                self._tray.showMessage(
                    t("app.name"),
                    t("backups.index_validate_failed"),
                    self._tray.icon(), 10000)
        except Exception:
            logger.debug("Could not raise a tray notice for index validation",
                         exc_info=True)

    @Slot(str, str)
    def _on_restore_blocked(self, game_name: str, message: str):
        """A restore refused an archive, or left files of it out, for safety
        (core.zip_guard). Every route that restores lands here, so the player
        hears it once whichever one it was: in a box when the window is up,
        from the tray when it is not (a game in front, say)."""
        title = t("backup.restore_blocked_title")
        if game_name:
            title = f"{title} - {game_name}"
        self._status_bar.showMessage(message.split("\n", 1)[0], 20000)
        if self.isVisible() and not self.isMinimized():
            warning_window_modal(self, title, message)
            return
        try:
            if self._tray is not None:
                self._tray.showMessage(title, message.split("\n", 1)[0],
                                       self._tray.icon(), 15000)
        except Exception:
            logger.debug("Could not raise a tray notice for a blocked restore", exc_info=True)

    @Slot()
    def _on_index_validation_recovered(self):
        msg = t("backups.index_validate_recovered")
        self._status_bar.showMessage(msg, 8000)

    # ── Monitor ───────────────────────────────────────────────────────────────

    def _setup_monitors(self):
        monitor = get_monitor()
        monitor.game_launched.connect(self._on_game_launched)
        monitor.game_exited.connect(self._on_game_exited)
        monitor.unknown_game_detected.connect(self._on_unknown_game)
        monitor.unknown_game_exited.connect(self._on_unknown_game_exited)
        monitor.game_match_unverified.connect(self._on_unverified_match)
        monitor.game_match_unverified_gone.connect(self._on_unverified_match_gone)
        monitor.game_path_changed.connect(self._on_game_path_changed)
        monitor.start()

        # A hand-registered destination waiting for its game is picked up the
        # moment that game appears — no periodic re-check, just this one
        # event, matched on the name coincidence.
        get_library().game_added.connect(self._on_library_game_added_refresh)

        from core.watcher import get_save_watcher
        self._watcher = get_save_watcher()
        self._watcher.save_changed.connect(self._on_save_changed)
        self._watcher.folder_appeared.connect(self._on_folder_appeared)
        self._watcher.start()

        lib = get_library()
        # Watcher is started lazily: watch_game is called in _on_game_launched
        # and unwatch_game in _on_game_exited, so no paths are watched at startup.
        lib.game_added.connect(lambda _: get_monitor().refresh_tracked())
        lib.bulk_finished.connect(lambda: get_monitor().refresh_tracked())
        self._last_known_paths: dict[str, list] = {
            e.id: list(e.save_paths) for e in lib.all_games()
        }
        def _on_game_updated(e):
            old_paths = self._last_known_paths.get(e.id)
            if old_paths != e.save_paths:
                self._last_known_paths[e.id] = list(e.save_paths)
                self._watcher.update_game_paths(e.id, e.save_paths)
        lib.game_updated.connect(_on_game_updated)

        # A program that has just become part of a game - added as a new game, or as another version on a card (the
        # path-changed prompt's choice) - is no longer unknown: the queue forgets it at once.
        def _prune_unknown_queue(_entry=None):
            try:
                from ui.unknown_history import pending_entries
                pending_entries()
            except Exception:
                logger.debug("Could not refresh the unknown-game queue", exc_info=True)

        lib.game_added.connect(_prune_unknown_queue)
        lib.game_updated.connect(_prune_unknown_queue)

        def _on_game_removed(gid: str):
            self._watcher.unwatch_game(gid)
            self._last_known_paths.pop(gid, None)
            # Clear seen_exes for this game so overlay re-fires if re-added
            mon = get_monitor()
            tracked = mon.get_tracked_snapshot()
            for key, entry in tracked.items():
                if entry is not None and entry.id == gid and entry.exe_path:
                    mon.clear_seen_exe(entry.exe_path)
            # Clear session suppression too
            self._session_shown_exes = {
                exe for exe in self._session_shown_exes
                if exe not in get_config().get("suppressed_overlay_apps", [])
            }

        lib.game_removed.connect(_on_game_removed)

    def _discover_pending_paths_for(self, entry, exe_dir: str, start_backup_timer: bool = True):
        """Scan *exe_dir* for actually-modified save folders and surface
        them for confirmation, exactly like the watchdog-driven discovery in
        _on_save_changed (extracted so a newly detected install location —
        see _on_game_path_changed's "add to this game"/"overwrite" actions —
        goes through the SAME confirmation surface as any other discovery,
        rather than writing to save_paths unseen)."""
        game_id = entry.id
        try:
            from core.watcher import get_pending_save_paths
            # Temporal correlation happens INSIDE the watcher now: events
            # rejected by the common-root name filter get buffered and
            # claimed when an attributed save lands in the same instant, so
            # they arrive here through get_pending_save_paths like any
            # other discovery.
            discovered = get_pending_save_paths(game_id, exe_dir)
            if discovered:
                # Identity, not string equality: the watcher reports a folder
                # with its on-disk casing while the open-file scan reports it
                # as the game opened it, and both spellings used to be kept
                # as two separate pending paths.
                from core.save_detector import path_identity as _pid
                added: list[str] = []
                with self._bg_scan_lock:
                    merged = list(self._pending_auto_scans.get(game_id, []))
                    known = {_pid(p) for p in merged}
                    for p in discovered:
                        if _pid(p) not in known:
                            known.add(_pid(p))
                            merged.append(p)
                            added.append(p)
                    self._pending_auto_scans[game_id] = merged
                if added:
                    for p in added:
                        logger.info(
                            f"Live tracking (watchdog) surfaced save path "
                            f"for {entry.name}: {p}{self._session_age_note(game_id)}")
                    # Live-update an already-open confirmation panel.
                    self._push_paths_to_open_scan_dialog(game_id, added)
                    # Kick the provisional-backup timer for a not-yet-confirmed
                    # game the first time live tracking surfaces something: the
                    # timer is only started at launch, when nothing was
                    # discovered yet, so without this the partial backups never
                    # begin. Guarded on "not already running" so repeated save
                    # events don't keep resetting the interval (which would
                    # starve the backup). Internally gated by auto_backup_enabled.
                    # (Not at the game's exit: there is no session left to back up during.)
                    if (start_backup_timer and not entry.save_paths
                            and game_id not in self._ingame_backup_timers):
                        self._start_ingame_backup_timer(entry)
        except Exception as e:
            logger.debug(f"Discovery bridge failed for {game_id}: {e}")

    @staticmethod
    def _session_age_note(game_id: str) -> str:
        """" (+12s into the session)" for a discovery log line, or "".

        Which mechanism found a folder and how long after launch is the whole
        answer to "why did this one arrive later than that one" — the open-file
        poll sees what the game holds open within seconds, the watcher only
        what is written afterwards."""
        try:
            started = get_monitor().tracked_process_start_time(game_id)
            if started > 0:
                import time as _t
                return f" (+{max(0, int(_t.time() - started))}s into the session)"  # i18n-ignore (log text)
        except Exception:
            pass
        return ""

    def _on_save_changed(self, game_id: str):
        """Save file changed (watchdog). One job now: DISCOVERY.

        The watchdog is the only thing that reliably sees atomic save
        writes — the 60s open-file poll misses them. Bridge the folders it
        just found into _pending_auto_scans so they get PROPOSED at the
        confirmation panel, and push them live into an already-open panel.
        This is what makes "I saved but nothing was proposed" work, and it
        surfaces the real save dir (e.g. game/saves) with nothing hardcoded.

        Deliberately does NOT trigger a backup — that used to happen here,
        reactively, on every debounced change, independent of
        backup_interval_sec. Actual backup creation is exclusively
        _ingame_backup_tick's job now: it runs on the configured interval,
        already skips via create_backup(force=False) when nothing changed,
        and (see below) gets started even pre-confirmation the first time
        discovery surfaces something.
        """
        entry = get_library().get_by_id(game_id)
        if not entry:
            return
        # Only while the game's process is running. A write is tied to a game by its process and its names, never by
        # timing alone: with no process there is nothing to tie it to, and a watch left armed after the game closed
        # (re-armed by a library edit - see SaveWatcher.update_game_paths) proposed whatever the rest of the machine
        # wrote for hours - Discord's caches, a RAR extraction, Windows' certificate cache.
        if not get_monitor().is_playing(game_id):
            logger.debug(f"Watcher event for {entry.name} ignored: the game is not running")  # i18n-ignore (log text)
            return

        # 1) Discovery — surface actually-modified folders for confirmation.
        # "Auto-scan save paths" (settings) is the switch of live detection, and this is the half of it that actually sees saves: the
        # open-file poll and the panel at exit obeyed it, the watcher did not - unticked, it went on proposing folders and starting
        # provisional backups. (Reactive backups, below, are another option: backup_during_game.)
        if get_config().get("auto_scan_on_exit", True):
            exe_dir = ""
            if entry.exe_path:
                try:
                    exe_dir = str(Path(entry.exe_path).parent)
                except Exception:
                    exe_dir = ""
            self._discover_pending_paths_for(entry, exe_dir)

        # Backup from here is OFF by default and stays that way for polling-only
        # setups. The scheduled _ingame_backup_tick runs on the configured
        # per-game interval and already skips via create_backup(force=False)
        # when nothing changed — that is the normal path.
        #
        # Only when "backup_during_game" is explicitly enabled does this also
        # back up *reactively*, the instant a watched save write is detected,
        # on top of the interval. Left as an opt-in because an autosave-heavy
        # engine (Ren'Py) writes every few seconds and would otherwise churn.
        if not get_config().get("backup_during_game", False):
            return
        if not entry.save_paths:
            # No confirmed path yet — exclusively the standalone provisional
            # mechanism's job (its own auto_backup_enabled check is internal).
            self._backup_provisional_paths(game_id, silent=True)
            return
        if entry.auto_backup_enabled:
            # notif_gated: while a regression/unbacked warning sits
            # unanswered, this still writes — as a temporary/pre_confirmation
            # backup rather than skipped outright — see _run_backup_job.
            self._backup_game(game_id, silent=True, notif_gated=True)

    def _on_game_launched(self, entry: GameEntry, exe_path: str):
        """Known game started.

        Ordering (per explicit product requirement): the cloud-saves check
        must resolve — download & restore, explicit decline, or dismiss —
        *before* the tracking notification/timers start, not concurrently
        with them. Previously both fired off two independently-scheduled
        timers racing for the same overlay widget; now cloud-check runs
        first and its own completion (in _on_cloud_check_result) is what
        triggers everything else via _start_tracking_after_cloud_check().
        """
        if not entry:
            return
        try:
            get_hotkey_manager().restart_listener("a game started")
        except Exception:
            logger.debug("Could not restart the hotkey listener", exc_info=True)

        # Bring back the notes and images that were pinned for THIS game.
        try:
            from ui.widgets.pins import get_pin_manager
            get_pin_manager().restore_open(entry.id)
        except Exception as e:
            logger.debug(f"Could not restore this game's pins: {e}")

        # Launching is the one moment a game is GUARANTEED to have its
        # executable. Orphan hand-added archives (and cloud saves) are offered
        # through _check_cloud_on_launch — same notification, no silent adopt.
        self._update_sidebar_status()

        # Ensure all background and page timers are fully stopped for gameplay
        self._on_window_minimized_or_hidden()
        # Minimise SaveSync to the tray for the duration of play (restored on
        # exit by _restore_from_tray_after_game).
        self._hide_to_tray_for_game()
        self._release_idle_documents(force_all=True)

        # Unconditional heavy memory trim at game start to maximise RAM
        # available for play. A second, identical call also fires ~600ms
        # from here via _start_tracking_after_cloud_check, once tracking
        # actually activates — kept deliberately: that path depends on the
        # cloud-check flow resolving, and this one doesn't, so losing this
        # one would mean no launch-time trim at all if that flow is ever
        # slow or doesn't fire the way it's expected to.
        from ui.helpers import trim_process_memory
        QTimer.singleShot(400, lambda: trim_process_memory(full=True))

        # Reset per-session dialog guard when game starts (allows dialog on next exit)
        if hasattr(self, '_scan_dialog_shown_this_session'):
            self._scan_dialog_shown_this_session.discard(entry.id)

        game_id = entry.id
        import weakref
        weak_self = weakref.ref(self)

        def _run_cloud_check_then_track(gid=game_id, exe=exe_path):
            s = weak_self()
            if s is None:
                return
            s._check_cloud_on_launch(
                gid,
                on_resolved=lambda show_toast=True: s._start_tracking_after_cloud_check(gid, exe, show_toast=show_toast),
            )

        # A short delay lets the process fully settle before we touch its
        # open files / hit the network — not tied to any overlay timer.
        QTimer.singleShot(400, _run_cloud_check_then_track)

    def _start_tracking_after_cloud_check(self, game_id: str, exe_path: str, show_toast: bool = True):
        """Second half of game-launch handling: watcher, in-game backup
        timer, live-tracking scan, and (conditionally) the "now tracking"
        overlay toast. Runs once the cloud-saves check has resolved for
        this game — see _on_game_launched / _check_cloud_on_launch.

        show_toast=False when _on_cloud_check_result is about to show (or
        just showed) a cloud notification for this same game: both calls
        target the same single overlay widget, and show_animated() cancels
        whatever animation is already in flight and restarts fresh on every
        call — so firing the plain "tracking" toast immediately before a
        cloud prompt, in the same synchronous call, doesn't queue politely,
        it visibly flickers (the toast's own fade-in gets cancelled and
        replaced within milliseconds by the cloud prompt's fade-in). The
        cloud prompt already conveys "we see this game running" on its own,
        so the generic toast is simply skipped rather than raced.
        """
        entry = get_library().get_by_id(game_id)
        if entry is None:
            return

        # Regression/unbacked detection at launch now happens inside
        # _on_cloud_check_result (see _check_cloud_on_launch) — one decision
        # tree, not this plus a separate call racing to reach the same
        # overlay. _check_save_regression still exists and still matters,
        # but only for its OTHER trigger: right after a SaveSync-initiated
        # restore, catching a launcher's sync racing that restore — see its
        # own after_restore=True call site.

        # Start watching save paths for this specific game now that it's running.
        # We also watch common save roots for games without configured paths so
        # that filesystem events can discover them (e.g. Godot AppData paths).
        self._watcher.watch_game(entry.id, entry.save_paths, game_name=entry.name)

        # Always start in-game backup timer (uses confirmed paths or pre-scanned).
        # fresh_session: the first automatic backup is a full interval after
        # launch, never seconds into it.
        self._start_ingame_backup_timer(entry, fresh_session=True)

        # Always start live-tracking background scan so newly created saves
        # are picked up even when the game already has confirmed paths.
        # The scan is lightweight (open-file poll) and only runs while playing.
        if get_config().get("auto_scan_on_exit", True):
            self._start_live_tracking_loop(entry)

        if show_toast and self._overlay and get_config().get("show_overlay_on_launch", True):
            from core.engines.game_engine import engine_display, engine_for_game
            self._overlay.show_game_launched(
                entry.name, exe_path,
                engine=engine_display(engine_for_game(entry)))

        # Hook heavy trim to tracking activation/notification: release memory for gameplay
        self._release_idle_documents(force_all=True)
        from ui.helpers import trim_process_memory
        QTimer.singleShot(600, lambda: trim_process_memory(full=True))

    def _on_live_tracking_setting(self, key: str, value) -> None:
        """"Auto-scan save paths" (live detection of saves while a game runs) was switched in Settings: it takes effect NOW, for the games
        being played. It was read only when a game started, and - to stop - on the loop's next 60-second beat: switched on in the middle
        of a game it did nothing until the next launch, and nothing said so either way."""
        if key != "auto_scan_on_exit":
            return
        try:
            if value:
                started = []
                for game in get_monitor().currently_playing():
                    if game.id not in self._live_tracking_timers:
                        self._start_live_tracking_loop(game)
                        started.append(game.name)
                logger.info("Live tracking switched ON in Settings%s",
                            f" - started for: {', '.join(started)}" if started else " (no game is running; it starts with the next one)")
            else:
                stopped = 0
                for game_id in list(self._live_tracking_timers):
                    timer = self._live_tracking_timers.pop(game_id, None)
                    if timer is not None:
                        timer.stop()
                        timer.deleteLater()
                        stopped += 1
                logger.info("Live tracking switched OFF in Settings%s",
                            f" - stopped for {stopped} running game(s)" if stopped else " (no game is running)")
        except Exception:
            logger.debug("could not apply the live-tracking setting", exc_info=True)

    def _start_live_tracking_loop(self, entry: GameEntry):
        """Poll open files every 60 s while game is running.

        Detected paths are immediately fed into:
        - _pending_auto_scans  (shown at game exit for confirmation)
        - backup timer          (temporary backups while playing)

        Games that already have a confirmed save path at session start
        get a backoff after the first few polls: the watcher is already
        covering that known path via filesystem events for the rest of
        the session, so the open-files poll's only remaining job is
        catching an *additional* location this session might create.
        That's still checked periodically, just far less often than
        every 60s for the entire session — every poll here pays a real
        cost (500ms-1200ms+ measured, even for a single process with no
        children, per NtQueryObject being slow to answer on Windows for
        certain handles) and paying it every minute for a multi-hour
        session for a path that's already known and already watched
        isn't buying much. A game with no confirmed path yet keeps
        polling at the normal rate indefinitely, since live-tracking is
        the only way that path is ever going to be found.
        """
        game_id = entry.id

        # Cancel any existing loop for this game
        existing = self._live_tracking_timers.pop(game_id, None)
        if existing:
            existing.stop()
            existing.deleteLater()

        _had_confirmed_path = bool(entry.save_paths)
        _EARLY_POLLS = 3                  # ~3 min at the normal rate
        _BACKOFF_INTERVAL_MS = 300_000    # then every 5 min instead of every 60s
        _poll_count = {"n": 0}

        def _stop():
            timer = self._live_tracking_timers.pop(game_id, None)
            if timer:
                timer.stop()
                timer.deleteLater()

        def _poll():
            # Switched off in settings mid-session. The gate at the call site
            # only decides whether to START, so without this a loop launched
            # before the user unticked the option kept polling open files for
            # the rest of the session.
            if not get_config().get("auto_scan_on_exit", True):
                logger.info(f"Live tracking disabled in settings — stopping for {game_id}")
                _stop()
                return
            # Stop polling once game exits. is_playing compares ids under
            # the monitor's lock; currently_playing() deep-copied every
            # tracked GameEntry to build a list this line immediately
            # reduced back to a set of ids — on the GUI thread, once a
            # minute, for the whole session.
            if not get_monitor().is_playing(game_id):
                _stop()
                return

            _poll_count["n"] += 1
            if _had_confirmed_path and _poll_count["n"] == _EARLY_POLLS:
                timer.setInterval(_BACKOFF_INTERVAL_MS)
                logger.info(f"[DIAG] live_tracking: backing off to "
                            f"{_BACKOFF_INTERVAL_MS // 1000}s for {game_id} — "
                            f"path already confirmed, {_EARLY_POLLS} polls "
                            f"in and nothing new so far")

            import threading
            game_name = entry.name
            exe_path  = entry.exe_path
            appid     = entry.appid
            _lock     = self._bg_scan_lock

            def _scan():
                try:
                    # Finding the pid belongs HERE, not on the GUI thread.
                    # find_game_process falls back to walking the process
                    # table and resolving executables when the game is not
                    # matched by id — the same work the monitor's own poll is
                    # deliberately slowed down for during a session, because
                    # that CPU belongs to the game. Running it on the GUI
                    # thread is a stall the user feels while typing.
                    _monitor = get_monitor()
                    pid = _monitor.find_game_process(game_id, exe_path or "")
                    if not pid:
                        # Fallback: a bridge exe still running under this id.
                        pid = _monitor.tracked_pid_for(game_id)
                    if not pid:
                        return

                    from core.save_detector import detect_save_paths
                    # A Wine/Proton game: the prefix it runs in is read from its own process (wherever the player keeps it).
                    try:
                        self._watcher.refresh_game_prefix(game_id, pid)
                    except Exception:
                        logger.debug("could not watch the game's prefix", exc_info=True)
                    # Known paths feed the temporal-correlation stage: a
                    # container folder written in the same instant as one of
                    # these is claimed even without any name linkage.
                    with _lock:
                        _known = list(self._pending_auto_scans.get(game_id, []))
                    _entry_now = get_library().get_by_id(game_id)
                    if _entry_now is not None:
                        _known = list(_entry_now.save_paths or []) + _known
                    paths = detect_save_paths(
                        game_name=game_name,
                        exe_path=exe_path,
                        pid=pid,
                        appid=appid,
                        live_only=True,
                        correlate_paths=_known or None,
                    )
                    if not paths:
                        return

                    # Merge newly found paths into pending (identity-based, so
                    # a differently-cased spelling of a folder the watcher
                    # already surfaced is not added a second time)
                    from core.save_detector import (
                        path_identity as _pid, is_rejected_save_path as _rejected)
                    with _lock:
                        existing_pending = self._pending_auto_scans.get(game_id, [])
                        merged = list(existing_pending)
                        known = {_pid(p) for p in merged}
                        # A path the game already has is not a discovery. It was logged as one at every launch
                        # (the pending list starts empty each session) - a confirmed registry key "found new"
                        # each time read as the game making a new key.
                        known |= {_pid(p) for p in ((_entry_now.save_paths or []) if _entry_now is not None else [])}
                        for p in paths:
                            if _pid(p) not in known:
                                known.add(_pid(p))
                                # Exactly the folders the user trashed for this
                                # game are not discoveries, however often the
                                # game opens something in them. Their
                                # neighbours and children are judged on their
                                # own (see is_rejected_save_path).
                                if _rejected(game_id, p):
                                    logger.debug(f"Live tracking: {p} was rejected for "
                                                 f"{game_name} — not proposed")
                                    continue
                                merged.append(p)
                                logger.info(f"Live tracking found new path for {game_name}: {p}"
                                            f"{self._session_age_note(game_id)}")
                        self._pending_auto_scans[game_id] = merged

                    # Re-start backup timer if it has no paths yet
                    from PySide6.QtCore import QMetaObject, Qt as _Qt
                    try:
                        QMetaObject.invokeMethod(self, "_on_live_paths_detected",
                                                 _Qt.ConnectionType.QueuedConnection)
                    except RuntimeError:
                        pass
                except Exception as e:
                    logger.debug(f"Live tracking poll failed for {game_name}: {e}")

            threading.Thread(target=_scan, daemon=True).start()

        timer = QTimer(self)
        timer.setInterval(60_000)   # poll every 60 s (until/unless backed off above)
        timer.timeout.connect(_poll)
        timer.start()
        self._live_tracking_timers[game_id] = timer
        logger.info("Live tracking started for %s: open files checked every 60 s, and the file watcher on its save folders", entry.name)

        # Also fire immediately (after a short delay so the process settles)
        QTimer.singleShot(1000, _poll)

    def _start_ingame_backup_timer(self, entry: GameEntry, fresh_session: bool = False):
        """Start a repeating timer to backup saves every N seconds while playing.

        Uses the per-game auto_backup_enabled flag and backup_interval_sec.
        The first tick is deferred by the remaining interval since last backup.

        *fresh_session*: the game has just been launched. Then the first tick
        is a FULL interval away, whatever the last backup's age says: the
        player has not played anything yet, the exit backup of the last session
        already holds the saves as they were, and a backup landing seconds into
        a launch is a copy of an unchanged state that the game's own start-up
        writes (settings, an autosave slot, persistent data) turned into a
        "new" one. A restart in the middle of a session (settings edit, a path
        found later) keeps the remaining-interval rule below instead.

        A tick this timer fires still isn't what writes over an unresolved
        regression/unbacked warning — _ingame_backup_tick itself skips while
        one is pending (see _launch_notification_pending); that gate, not
        the delay before the first tick, is what actually protects this
        window.
        """
        if not entry:
            return

        self._stop_ingame_backup_timer(entry.id)
        # Per-game flag controls in-game periodic backup (no separate global toggle needed)
        if not entry.auto_backup_enabled:
            return

        interval_ms = max(30, entry.backup_interval_sec) * 1000

        # How long ago the clock last started: the later of the last backup and
        # the last restore. A restore puts saves on disk that no backup of this
        # session produced, so counting from the backup before it let the first
        # tick land seconds after the restore and back up the state the player
        # had just chosen to go to.
        first_delay_ms = interval_ms
        age_s = None
        if entry.last_backed_up and not fresh_session:
            try:
                from datetime import timezone
                from dateutil.parser import parse as _parse
                age_s = (
                    __import__('datetime').datetime.now(timezone.utc)
                    - _parse(entry.last_backed_up)
                ).total_seconds()
            except Exception:
                age_s = None
        try:
            since_restore = (None if fresh_session
                             else get_backup_manager().seconds_since_restore(entry.id))
        except Exception:
            since_restore = None
        if since_restore is not None and (age_s is None or since_restore < age_s):
            age_s = since_restore
        if age_s is not None:
            remaining_s = entry.backup_interval_sec - age_s
            if remaining_s > 5:
                # Wait out the remaining interval before the first backup
                first_delay_ms = int(remaining_s * 1000)
                logger.debug(
                    f"In-game backup timer: first tick in {remaining_s:.0f}s "
                    f"(last backup or restore was {age_s:.0f}s ago) for {entry.name}"
                )
            else:
                first_delay_ms = interval_ms

        timer = QTimer(self)
        timer.setSingleShot(False)
        timer.setInterval(interval_ms)
        timer.timeout.connect(lambda gid=entry.id: self._ingame_backup_tick(gid))
        # Use a one-shot timer for the first delayed tick, then switch to repeating
        if first_delay_ms != interval_ms:
            timer.setSingleShot(True)
            def _first_tick(gid=entry.id, t=timer, iv=interval_ms):
                self._ingame_backup_tick(gid)
                t.setSingleShot(False)
                t.setInterval(iv)
                try:
                    t.timeout.disconnect()
                except Exception:
                    pass
                t.timeout.connect(lambda: self._ingame_backup_tick(gid))
                t.start()
            try:
                timer.timeout.disconnect()
            except Exception:
                pass
            timer.timeout.connect(_first_tick)
        timer.start(first_delay_ms if first_delay_ms != interval_ms else interval_ms)
        self._ingame_backup_timers[entry.id] = timer
        logger.debug(
            f"In-game backup timer started for {entry.name} "
            f"(interval={entry.backup_interval_sec}s, first_tick_in={first_delay_ms//1000}s)"
        )

    def _stop_ingame_backup_timer(self, game_id: str):
        timer = self._ingame_backup_timers.pop(game_id, None)
        if timer:
            timer.stop()
            timer.deleteLater()

    @Slot(str)
    def _on_backup_restored_reset_timer(self, game_id: str):
        """A restore just finished: start the in-game backup clock over.

        The running timer was counting towards a backup of the saves as they
        were BEFORE the restore; its next tick would land on the restored
        state at some arbitrary point in the interval and file it as a new
        backup right after the player chose it. Restarting makes it a full
        interval away (_start_ingame_backup_timer measures from the later of
        the last backup and the restore). Timers are keyed by LIBRARY id while
        the signal carries the backup's own, which differ for an adopted
        archive — so any running timer whose game was restored just now is
        restarted, not only the one the signal names.
        """
        try:
            mgr = get_backup_manager()
            for gid in list(self._ingame_backup_timers):
                since = mgr.seconds_since_restore(gid)
                if since is None or since > 30:
                    continue
                entry = get_library().get_by_id(gid)
                if entry:
                    self._start_ingame_backup_timer(entry)
                    logger.info(
                        f"In-game backup timer restarted for {entry.name} "
                        f"after a restore")
        except Exception:
            logger.debug("Could not restart the in-game backup timer after a "
                         "restore", exc_info=True)

    def _launch_notification_pending(self, game_id: str) -> bool:
        """True while a regression/unbacked warning for this game is still
        unresolved — shown and re-summonable, but not yet acted on (see
        show_save_reverted's action handlers in _on_overlay_action, which
        pop these dicts on resolution; _restore_after_regression also does
        for the after-restore path).

        Every automatic backup trigger (the in-game timer, the reactive
        backup_during_game path, the exit backup) checks this and, while
        it's true, files a temporary (pre_confirmation) backup instead of
        a real one — see create_backup's own pre_confirmation/notif_gated
        docs. Writing a REAL backup over content the player hasn't weighed
        in on yet would fold it into trusted history as if it were
        ordinary new progress — the newest backup would then just BE this
        same unverified state, so the warning's own "restore last backup"
        action would restore it right back instead of to anything
        actually known-good. A temporary one protects the data without
        that risk: nothing promotes or uploads it except the player's own
        explicit choice.
        """
        if game_id in self._pending_regression:
            return True
        return self._pending_cloud_notification.get(game_id) in ("regression", "unbacked")

    def _ingame_backup_tick(self, game_id: str):
        """Periodic backup tick — runs backup in a background thread to avoid GUI freeze."""
        # If game is no longer tracked as playing, cancel the timer
        playing_ids = {e.id for e in get_monitor().currently_playing()}
        if game_id not in playing_ids:
            self._stop_ingame_backup_timer(game_id)
            return
        entry = get_library().get_by_id(game_id)
        if not entry or not entry.auto_backup_enabled:
            self._stop_ingame_backup_timer(game_id)
            return

        if not entry.save_paths:
            # No confirmed path yet for this game — exclusively the
            # provisional mechanism's job (see _backup_provisional_paths),
            # standalone and never merged with the normal backup pipeline
            # below. The timer keeps running either way (a path may still
            # get confirmed mid-session); nothing more to do on this tick.
            self._backup_provisional_paths(game_id, silent=True)
            return

        backup_paths = entry.save_paths
        if not backup_paths:
            self._stop_ingame_backup_timer(game_id)
            return

        # Run backup in a thread to avoid blocking the GUI.
        # Re-fetch the entry inside the thread to avoid racing with
        # concurrent updates (e.g. save path changes on the GUI thread).
        import threading
        _game_id = game_id
        _name = entry.name
        _paths = list(backup_paths)
        _excluded = list(entry.excluded_save_paths or [])
        _exe = entry.exe_path
        _cfn = entry.computed_folder_name
        _name_history = list(entry.name_history) if entry.name_history else []
        # Still a mystery which entry this really is: file it temporary,
        # same as an unconfirmed auto-add — see _identity_still_ambiguous.
        _identity_alts = self._identity_still_ambiguous(game_id)
        # An unresolved regression/unbacked warning is the OTHER existing
        # reason a backup stays temporary (see create_backup's
        # pre_confirmation) — reusing it here instead of skipping the tick
        # outright means the session is never left completely unprotected
        # while the warning sits unanswered, but nothing written during
        # that window is trusted as real history either: excluded from
        # cloud upload, never auto-promoted (see the action handlers in
        # _on_overlay_action, which promote/discard explicitly on the
        # player's own choice — nothing does either one automatically).
        # Still subject to the SAME local rotation/retention limits as any
        # other backup, though — an unresolved one ages out on schedule
        # rather than piling up forever.
        _notif_pending = self._launch_notification_pending(_game_id)
        _pre_confirm = bool(_identity_alts) or _notif_pending
        # A provisional entry needs its own note — the plain "auto
        # (in-game)" text a trusted tick's backup gets doesn't say
        # anything is pending. Identity takes priority when (rarely) both
        # apply at once: it's the older, more fundamental mystery.
        _note = (t('main.auto_pending_identity') if _identity_alts
                else t('main.auto_pending_review') if _notif_pending
                else t('main.auto_in_game'))

        def _do_backup():
            max_mb = get_config().get("max_backup_size_mb", 512)
            mgr = get_backup_manager()
            backup, created = mgr.create_backup(
                _game_id, _name, _paths,
                exe_path=_exe,
                note=_note, max_size_mb=max_mb, force=False,
                computed_folder_name=_cfn,
                name_history=_name_history,
                excluded_paths=_excluded,
                pre_confirmation=_pre_confirm,
                identity_alternates=_identity_alts,
                return_status=True,
                # The periodic backup: marked so lists that report what
                # happened (the Overview's recent activity) can leave out the
                # one that repeats every few minutes for as long as a game runs.
                extra_metadata={mgr.TIMER_BACKUP_KEY: True},
            )
            # Its own tag, independent of _identity_alts — see
            # mark_notif_gated's own docstring for why the two must stay
            # distinguishable.
            if backup and _notif_pending:
                mgr.mark_notif_gated(backup.backup_id)
            if created:
                from datetime import datetime, timezone as _tz
                get_library().update_game_fields(
                    _game_id,
                    last_backed_up=datetime.now(_tz.utc).isoformat(),
                    machine_id=get_machine_id(),
                )
                # Specifically the notif-pending reason stays quiet —
                # "Backup created" would contradict an overlay in the same
                # session still warning this content isn't trusted. The
                # pre-existing identity-ambiguous reason keeps its toast,
                # unchanged.
                if not _notif_pending:
                    # Signal the GUI thread to show the in-game backup notification
                    from PySide6.QtCore import QMetaObject, Qt as _Qt
                    try:
                        QMetaObject.invokeMethod(
                            self, "_show_ingame_backup_notif",
                            _Qt.ConnectionType.QueuedConnection,
                        )
                    except RuntimeError:
                        pass

        t_backup = threading.Thread(target=_do_backup, daemon=True)
        t_backup.start()




    @Slot()
    def _show_ingame_backup_notif(self):
        """Show backup notification for the currently playing game.
        Called on the main thread from _ingame_backup_tick's background thread.
        """
        if not self._overlay:
            return
        playing = get_monitor().currently_playing()
        if not playing:
            return
        entry = playing[0]
        if get_config().get("show_overlay_on_backup", True):
            self._overlay.show_backup_done(entry.name, game_id=entry.id)

    @Slot()
    def _show_ingame_provisional_backup_notif(self):
        """Show the TEMPORARY-backup notification for the currently playing
        game. Independently silenceable from the normal one (see
        Overlay.show_provisional_backup_done — its own notif_type means the
        per-game "don't show again" link only suppresses this variant).
        Called on the main thread from _backup_provisional_paths's
        background thread.
        """
        playing = get_monitor().currently_playing()
        if not playing:
            return
        entry = playing[0]
        # A provisional backup now exists for this game: flip its library card
        # badge from "no saves" to "provisional" immediately, without waiting
        # for a full rebuild or a page change.
        try:
            self._library_page.refresh_game_status(entry.id)
        except Exception:
            pass
        if self._overlay and get_config().get("show_overlay_on_backup", True):
            self._overlay.show_provisional_backup_done(entry.name, game_id=entry.id)

    @Slot()
    def _on_live_paths_detected(self):
        """Called on the main thread after a live-tracking scan merged new
        paths into _pending_auto_scans.

        Re-starts the in-game backup timer only for games that are *currently
        playing* and still have no confirmed paths — the timer was started at
        launch, when nothing was discovered yet, so without this kick the
        provisional backups would never begin for poll-discovered paths
        (the watchdog bridge does the same kick for its own discoveries).
        """
        from core.monitor import get_monitor as _gm
        playing_ids = {e.id for e in _gm().currently_playing()}
        with self._bg_scan_lock:
            pending_ids = [gid for gid, paths in self._pending_auto_scans.items()
                           if paths]
        for game_id in pending_ids:
            # Only act on currently-playing games — results for a game that
            # already exited must not bleed into a later session.
            if game_id not in playing_ids:
                continue
            entry = get_library().get_by_id(game_id)
            if not entry:
                continue
            if entry.save_paths:
                continue  # already has confirmed paths — timer running
            if game_id not in self._ingame_backup_timers:
                # _start_ingame_backup_timer reads _pending_auto_scans itself
                self._start_ingame_backup_timer(entry)
                logger.info(
                    f"Re-started backup timer for {entry.name} "
                    "after live path detection"
                )

    def _on_game_exited(self, entry: GameEntry):
        # Guard FIRST: the monitor can emit false positives when a poll briefly
        # misses the process. Teardown (watcher, in-game backup timer, live
        # tracking, pins) must not run until we confirm the process is gone —
        # otherwise a blip leaves those down for poll_interval + ~6s until
        # game_launched re-arms them, with pinned notes flickering off/on.
        if entry.exe_path:
            exe_name = Path(entry.exe_path).name
            still_running = False
            try:
                import psutil
                for proc in psutil.process_iter(('pid', 'name', 'exe')):
                    try:
                        pinfo = proc.info
                        if pinfo.get('exe'):
                            if Path(pinfo['exe']).resolve() == Path(entry.exe_path).resolve():
                                still_running = True
                                break
                        elif pinfo.get('name', '').lower() == exe_name.lower():
                            if proc.is_running():
                                still_running = True
                                break
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        continue
            except Exception:
                pass  # fallback: treat as genuine exit
            if still_running:
                logger.debug(
                    f"_on_game_exited: {entry.name!r} process still running — "
                    "ignoring false-positive exit (no teardown)"
                )
                return

        self._update_sidebar_status()
        # The memory-trim timer was stopped outright while this game was
        # running (see _on_auto_memory_trim_tick) — revive it. start() with
        # no argument resumes at whatever interval was in force when the
        # game launched, NOT the floor: the exit-time deep trim below
        # (_release_idle_documents + trim_process_memory(full=True)) has
        # already reclaimed everything the game's departure freed, so the
        # next routine tick has nothing to find and snapping back to the
        # 60 s floor would just spend a barren tick and re-climb the
        # backoff it had already earned before the session started.
        if hasattr(self, "_auto_memory_trim_timer"):
            self._auto_memory_trim_timer.start()
        # A save made in the last seconds before quitting had not reached the discovery yet (its debounce), and
        # nothing the watcher reports after the exit is taken (see _on_save_changed). What the watcher holds for
        # this game is surfaced now, while it still holds it, so the panel shown at exit has it.
        if get_config().get("auto_scan_on_exit", True):
            try:
                _exit_exe_dir = str(Path(entry.exe_path).parent) if entry.exe_path else ""
            except Exception:
                _exit_exe_dir = ""
            self._discover_pending_paths_for(entry, _exit_exe_dir, start_backup_timer=False)
        self._stop_ingame_backup_timer(entry.id)
        # Stop watching save paths for this game — no need to watch when not running
        self._watcher.unwatch_game(entry.id)

        # Stop live tracking polling loop
        lt = self._live_tracking_timers.pop(entry.id, None)
        if lt:
            lt.stop()
            lt.deleteLater()

        # A note started during the session and never saved anywhere has
        # nothing to be restored from, so it goes with the session. The saved
        # ones come off the screen too, but are remembered against this game.
        try:
            from ui.widgets.pins import get_pin_manager
            _pins = get_pin_manager()
            _pins.discard_unsaved()
            _pins.stow_game(entry.id)
        except Exception as e:
            logger.debug(f"Could not put this game's pins away: {e}")

        # If the app is still in modal/blur mode when the game closes, dismiss it
        if self._is_modal_mode:
            self._hide_modal_app()

        # Re-fetch entry from library to get current save_paths (may have been updated during gameplay)
        entry = get_library().get_by_id(entry.id) or entry

        # Genuine exit — bring the window back from the tray (unless another
        # game is still playing).
        self._restore_from_tray_after_game(entry.id)

        # Release any priority prompt tied to this game's exe so a now-closed
        # game can't wedge later notifications.
        if self._overlay and entry.exe_path:
            self._overlay.clear_priority_for(entry.exe_path, game_id=entry.id)

        # Backup on exit (if enabled and game has save paths).
        # We do NOT force the backup: if nothing changed since the last
        # backup the hash check in create_backup will skip it silently,
        # preventing a redundant sync+notification when the game is reopened.
        config = get_config()
        if self._launch_notification_pending(entry.id):
            # Still writes (notif_gated=True below) rather than being
            # skipped outright — this session's progress is never left
            # completely unprotected — but as a temporary pre_confirmation
            # backup, same as the reactive in-game path. _on_backup_done
            # withholds auto_sync_after_backup for a pre_confirmation
            # result specifically, so nothing goes up to the cloud either
            # until the warning is answered.
            logger.info(
                f"Exit backup for {entry.name}: unresolved regression/"
                f"unbacked warning, filing temporary instead of skipping")
        if config.get("backup_on_exit", True) and entry.auto_backup_enabled and entry.save_paths:
            logger.info(f"Game exited — checking for exit backup for {entry.name}")
            # exit_backup: the last chance to capture this session, so the
            # 30 s debounce between backups must not hold it off.
            self._backup_game(entry.id, force_full=False, notif_gated=True,
                              exit_backup=True)
        else:
            self._release_idle_documents(force_all=True)
            from ui.helpers import trim_process_memory
            QTimer.singleShot(400, lambda: trim_process_memory(full=True))
        # Trigger auto scan confirmation for this specific game if needed
        self._check_auto_scan_for_game(entry)

    def _on_unknown_game_exited(self, exe_path: str):
        """An unregistered process exited. We track and scan ONLY games the user
        added to the library, so a non-library process closing must NOT open an
        add / auto-scan dialog — prompting on the exit of every arbitrary app
        (e.g. Notepad) would flood the user. The start-time unknown-game overlay
        notification is the sole touchpoint for adding an unknown game; here we
        only release the detection guards so a relaunch can re-notify."""
        # Release any priority prompt / detection guards tied to this exe: a
        # prompt whose subject just closed must not wedge detection by deferring
        # later notifications, and clearing the per-session/monitor guards lets
        # a relaunch re-fire the unknown-game notification.
        if self._overlay:
            self._overlay.clear_priority_for(exe_path)
        self._session_shown_exes.discard(exe_path)
        self._overlay_shown_exes.discard(exe_path)
        try:
            get_monitor().clear_seen_exe(exe_path)
        except Exception:
            pass
        self._pending_unknown.pop(exe_path, None)

    def _on_unverified_match(self, entry, proc_name: str):
        """A process matched *entry* by name only (its path was unreadable).

        The monitor has deliberately NOT started tracking it. Ask the user
        whether it really is that game — the alternative, guessing, can file
        one game's saves under another. The answer is persisted by the
        monitor, so this appears once per executable name.
        """
        if not entry or not self._overlay:
            return
        # Unresolved until the user answers — kept here so the hotkey can
        # re-summon it, exactly like an unanswered cloud prompt. Without this
        # a dismissed prompt is unrecoverable: the monitor won't re-ask this
        # session and the game stays untracked with no way back.
        self._pending_unverified[(proc_name, entry.id)] = entry.name
        self._overlay.show_unverified_match(entry.name, proc_name, entry.id)

    def _on_unverified_match_gone(self, proc_name: str, game_id: str):
        """The process exited before the user answered — take the prompt down
        rather than leave a question about something that no longer runs."""
        self._pending_unverified.pop((proc_name, game_id), None)
        if self._overlay:
            self._overlay.dismiss_unverified_match(proc_name, game_id)

    @staticmethod
    def _same_install_as_card(entry, exe_path: str) -> bool:
        """Is *exe_path* a program of the install the card already holds (a 64-bit build beside the 32-bit one) rather than the game from somewhere else? Decides
        what the question says: 'a different program of its folder', or 'a different location'."""
        from core.exe_stems import shares_install
        try:
            return any(held and shares_install(held, exe_path) for held, _lbl in entry.all_exe_paths())
        except Exception:
            return False

    def _on_game_path_changed(self, entry, new_exe_path: str, alt_ids=None):
        """*entry* was matched by name/stem but is running from a path that
        differs from the one on record — offer to track it, overwrite the
        primary, or split it into its own library entry. Tracking already
        proceeded (see core/monitor.py's game_path_changed docstring), so
        this is advisory only, not a gate.

        *alt_ids* are other library entries whose name matched just as well
        — resolved to (id, name) pairs here and offered on the overlay as
        "it's actually this one" corrections, for the not-unusual case of
        more than one entry sharing a common name."""
        if not entry or not self._overlay:
            return
        lib = get_library()
        alternates = []
        for gid in (alt_ids or []):
            if gid == entry.id:
                continue
            g = lib.get_by_id(gid)
            if g:
                alternates.append((g.id, g.name))
        # alternates travel with the pending entry, not just the name — a
        # hotkey re-summon (see _show_manual_forced) must offer the same
        # "it's actually …" corrections the live prompt did, not a version
        # that silently lost them.
        self._pending_path_changed[(entry.id, new_exe_path)] = (entry.name, alternates)
        self._overlay.show_path_changed(entry.name, entry.id, new_exe_path, alternates,
                                        same_install=self._same_install_as_card(entry, new_exe_path))

    def _on_path_changed_expired(self, context: str):
        """show_path_changed timed out with nobody clicking anything. Nothing is
        done: a path is added to a game only by the answer, never by silence.
        (The prompt no longer expires on its own; this stays for anything that
        still raises the signal.) The pending entry is left in
        _pending_path_changed, so the hotkey can bring the question back."""
        return

    def _identity_still_ambiguous(self, game_id: str) -> list:
        """The (game_id, name) alternates still on offer for *game_id*'s
        own name-similarity match, or [] once it's settled — an
        unanswered show_path_changed prompt with alternates still
        attached (see _on_game_path_changed). Truthy/falsy like a plain
        ambiguous/not-ambiguous check, but callers that also need to
        RECORD the candidates (create_backup's own identity_alternates,
        so the question survives a restart — see BackupManager's
        has_identity_pending_backups) get them for free here instead of
        a second lookup. Resolved at _apply_path_add_version /
        _apply_path_overwrite / _apply_path_reassign / _apply_path_new_game,
        or at the save-confirm panel's identity banner
        (_on_identity_choice_from_scan)."""
        for (gid, _exe), (_name, alternates) in self._pending_path_changed.items():
            if gid == game_id and alternates:
                return alternates
        return []

    def _recheck_cloud_after_identity_resolved(self, game_id: str):
        """A launch-time cloud check was withheld while *game_id* was still
        an identity mystery (see _on_cloud_check_result's own guard, in
        main_window_cloud.py) — now that it's answered, run it for real,
        for whichever entry it resolved to. Only when the game is still
        actually running: a mystery resolved at the save-confirm panel's
        identity banner, after the session already ended, has nothing live
        left to prompt about — the ordinary exit-time flow already covers
        that case on its own."""
        if any(g.id == game_id for g in get_monitor().currently_playing()):
            self._check_cloud_on_launch(game_id)

    def _rebase_save_paths_to_new_exe(self, entry, new_exe_path: str, old_exe: str = "") -> dict:
        """Rebase any save path kept alongside *old_exe* (default:
        entry.exe_path — pass it explicitly when the primary has already
        been swapped to *new_exe_path* by the time this runs) onto the same
        relative spot under *new_exe_path* — the same relative-offset
        resolution a restore to a different location already uses
        (core.library.rebase_path_for_new_exe, factored out of the Add/Edit
        dialog's own exe-change handling). An install-folder-relative save
        just keeps working after the move; one that already lives somewhere
        unrelated to the install folder (AppData, Documents, …) needs no
        rebasing and is left exactly as it was.

        Pure bookkeeping — only SaveSync's own tracking pointer moves here,
        never any actual file. Returns {old_path: new_path} for every path
        that actually moved (empty when nothing did, same falsy contract
        the old bool return had) so a caller that also wants to carry the
        real save DATA across (see _carry_rebased_save_data) knows exactly
        which pairs are eligible — a path with no entry here was never
        install-relative to begin with and must never be touched by that
        copy either."""
        old_exe = old_exe or entry.exe_path
        if not old_exe or not entry.save_paths:
            return {}
        from core.library import rebase_path_for_new_exe
        rebased = []
        changed = False
        for p in entry.save_paths:
            hit = rebase_path_for_new_exe(old_exe, new_exe_path, p)
            if hit is None:
                rebased.append(p)
                continue
            new_p, chain = hit
            entry.record_path_chain(new_p, chain)
            rebased.append(new_p)
            if new_p != p:
                changed = True
        if not changed:
            return {}
        full_map = dict(zip(entry.save_paths, rebased))
        entry.excluded_save_paths = [
            full_map.get(p, p) for p in (entry.excluded_save_paths or [])
        ]
        entry.save_paths = rebased
        return {p: n for p, n in full_map.items() if p != n}

    def _copy_save_into_empty_target(self, old_path: Path, new_path: Path, force: bool = False):
        """Carry the actual save DATA from *old_path* to *new_path* — a
        rebase (see _rebase_save_paths_to_new_exe) only ever repoints
        SaveSync's own tracking, never touches a file; this is the step
        that makes the move real for the player too. *force* skips the
        emptiness re-check — set only by the explicit "yes, overwrite"
        answer to the conflict this same method raises when it isn't
        forced (see _carry_rebased_save_data), never on its own say-so."""
        from core.library import copy_save_data
        copy_save_data(old_path, new_path, force=force)

    def _carry_rebased_save_data(self, entry, new_exe_path: str, moved: dict):
        """Copy the real save data for every (old_path, new_path) pair in
        *moved* — always a subset of entry.save_paths that a rebase just
        found to be genuinely install-folder-relative (see
        _rebase_save_paths_to_new_exe's own docstring for why an
        AppData/Documents-style path never appears here at all). A target
        that's already empty gets the copy immediately, no questions asked
        — nothing there to lose. A target that already carries its own
        content is never touched here: collected instead and handed to
        the exact same "does this already have its own saves?" ask
        _apply_path_overwrite uses, so the two paths that can raise it
        read as one consistent question to the player, not two."""
        from core.library import path_has_content
        conflicts: dict = {}
        for old_p, new_p in moved.items():
            old_path, new_path = Path(old_p), Path(new_p)
            if not old_path.exists():
                continue
            if path_has_content(new_path):
                conflicts[old_p] = new_p
                continue
            self._copy_save_into_empty_target(old_path, new_path)
        if conflicts and self._overlay:
            self._pending_carry_conflict[(entry.id, new_exe_path)] = conflicts
            self._overlay.show_overwrite_saves_conflict(
                entry.name, entry.id, new_exe_path, is_data_copy=True)

    def _apply_path_add_version(self, entry, new_exe_path: str):
        """"Add to this game" — the version is registered HERE, by the answer: the
        monitor only tracks the process as it arrives and raises the question
        (core/monitor.py's _settle_path_change); nothing is added before the
        player says so. Then the "transfer": rebase
        install-folder-relative save paths onto the new location, same as
        a restore does, then carry the actual save DATA across too (see
        _carry_rebased_save_data) — nothing here asks the user anything
        unless that copy itself lands on a target that already has its
        own content, which escalates through the same ask Overwrite uses.

        This IS the identity confirmation when alternates were on offer
        (the primary button's own click, whatever the dropdown also
        held) — any backup taken while that was still a mystery gets
        promoted out of temporary status right here, same game_id."""
        entry = get_library().get_by_id(entry.id) or entry
        entry.record_exe_version(new_exe_path)
        get_library().update_game(entry)
        moved = self._rebase_save_paths_to_new_exe(entry, new_exe_path)
        if moved:
            get_library().update_game(entry)
            self._carry_rebased_save_data(entry, new_exe_path, moved)
        get_backup_manager().promote_pre_confirmation_backups(
            entry.id, note=t('main.auto_confirmed'), include_identity_pending=True)
        self._recheck_cloud_after_identity_resolved(entry.id)
        if moved:
            # The save paths now point at the new install: back that up now.
            self.on_game_config_changed(entry.id, "save paths (new version)")

    def _apply_path_overwrite(self, entry, new_exe_path: str):
        """Replace the primary path outright — a version entry for it (one an
        older build registered on its own) is removed rather than kept, per the
        "overwrite discards it" rule (add-a-version and overwrite would
        otherwise do the same thing). The primary always swaps immediately; whether save_paths
        get rebased onto it depends on what's already there:

        - the ordinary case (a plain reinstall/update — nothing of its own
          at the new location yet) rebases automatically, same as "add to
          this game";
        - if the new location already has its OWN save content (e.g. this
          "version" was already played a while under live tracking), that's
          a second, independent save history — rebasing onto it would
          silently start treating the two as the same. Ask first via the
          overlay (show_overwrite_saves_conflict); unanswered defaults to
          NOT rebasing (save_paths keep pointing at the old location, which
          stays tracked in place) rather than risking the wrong one.

        The conflict check isn't limited to CONFIRMED save_paths — a game
        whose paths were only just discovered by live tracking and never
        clicked-to-confirm yet (still sitting in _pending_auto_scans) can
        carry just as real a save history at the old location, and the same
        question applies: not yet "registered" doesn't mean not real.

        Also an identity confirmation, same as "add to this game" — the
        save-path question below is separate and may still need asking,
        but WHICH entry this is was just answered, so any backup taken
        while that was a mystery is promoted right here regardless of
        which save-path branch runs next.
        """
        get_backup_manager().promote_pre_confirmation_backups(
            entry.id, note=t('main.auto_confirmed'), include_identity_pending=True)
        self._recheck_cloud_after_identity_resolved(entry.id)
        entry.remove_exe_version(new_exe_path)
        old_exe = entry.exe_path
        entry.exe_path = new_exe_path
        entry.record_exe_hints(new_exe_path)
        from core.library import rebase_targets_have_existing_saves
        with self._bg_scan_lock:
            pending = list(self._pending_auto_scans.get(entry.id, []))
        check_paths = list(dict.fromkeys(list(entry.save_paths or []) + pending))
        if old_exe and rebase_targets_have_existing_saves(old_exe, new_exe_path, check_paths):
            get_library().update_game(entry)   # primary swap persists regardless of the answer
            self._pending_overwrite_conflict[(entry.id, new_exe_path)] = old_exe
            if self._overlay:
                self._overlay.show_overwrite_saves_conflict(entry.name, entry.id, new_exe_path)
            return
        moved = self._rebase_save_paths_to_new_exe(entry, new_exe_path, old_exe=old_exe)
        get_library().update_game(entry)
        if moved:
            self._carry_rebased_save_data(entry, new_exe_path, moved)
            self.on_game_config_changed(entry.id, "save paths (new install)")

    def _resolve_overwrite_saves_conflict(self, game_id: str, new_exe_path: str, do_rebase: bool):
        """Answer to show_overwrite_saves_conflict — two different questions
        can land here, told apart by which pending dict actually holds the
        key (never both at once: a primary swap and an "add/reassign a
        version" are mutually exclusive choices for the same context):

        - _pending_overwrite_conflict (from _apply_path_overwrite): rebase
          onto the new location now (its EXISTING content becomes what's
          tracked from here on — nothing is copied over it), or leave
          save_paths exactly where they were (the old location stays
          tracked, independently of whatever is at the new one).
        - _pending_carry_conflict (from _carry_rebased_save_data): the
          tracking pointer already moved: this is only asking whether to
          copy the OLD save data over the new location's own existing
          content, or leave that content untouched. "Keep both" here does
          nothing further — declining the copy already leaves it alone."""
        key = (game_id, new_exe_path)
        old_exe = self._pending_overwrite_conflict.pop(key, None)
        if old_exe is not None:
            if not do_rebase:
                return
            entry = get_library().get_by_id(game_id)
            if not entry:
                return
            if self._rebase_save_paths_to_new_exe(entry, new_exe_path, old_exe=old_exe):
                get_library().update_game(entry)
                self.on_game_config_changed(entry.id, "save paths (new install)")
            return
        conflicts = self._pending_carry_conflict.pop(key, None)
        if conflicts and do_rebase:
            for old_p, new_p in conflicts.items():
                self._copy_save_into_empty_target(Path(old_p), Path(new_p), force=True)

    def _apply_path_new_game(self, entry, new_exe_path: str):
        """Split the new path off into its own library entry — same
        name/cover/tags/engine, but its own id and, deliberately, its own
        FRESH save paths: unlike the other two choices this is a different
        game as far as tracking goes, so it goes through normal discovery
        instead of inheriting/rebasing the original's.

        Also solves the identity mystery as "neither" — any backup taken
        against *entry* while that was still undecided was never really
        this game's own history; it belongs with the split-off clone
        instead, moved and promoted there (see BackupManager.adopt_backups'
        own only_identity_pending), never left stranded on the entry it
        turned out not to be."""
        entry.remove_exe_version(new_exe_path)   # stays with the split-off entry, not this one
        get_library().update_game(entry)
        from core.library import GameEntry
        clone = GameEntry(
            name=entry.name,
            exe_path=new_exe_path,
            engine=entry.engine,
            icon_path=entry.icon_path,
            tags=list(entry.tags or []),
        )
        clone.record_name(entry.name)
        clone.record_exe_hints(new_exe_path)
        get_library().add_game(clone)
        get_backup_manager().adopt_backups(
            entry.id, clone.id, clone.name, to_exe_path=new_exe_path,
            only_identity_pending=True)
        try:
            exe_dir = str(Path(new_exe_path).parent)
        except Exception:
            exe_dir = ""
        if exe_dir:
            self._discover_pending_paths_for(clone, exe_dir)
        self._recheck_cloud_after_identity_resolved(clone.id)

    def _apply_path_reassign(self, wrong_entry, correct_entry, new_exe_path: str):
        """The auto-tracked match was the wrong one of several library
        entries sharing a common name — move *new_exe_path* off
        *wrong_entry* and onto *correct_entry* instead, same as "add to
        this game" would have done had the right entry been picked first,
        carried save data included. The wrong entry's OWN real history is
        never touched — only just auto-registered as a version, never
        played under that id — but any backup TAKEN during the session
        while this was still a mystery (see _identity_still_ambiguous) was
        filed there temporarily and is real, wanted history; it moves
        across to correct_entry too, promoted out of temporary status by
        the same move (adopt_backups' only_identity_pending)."""
        wrong_entry.remove_exe_version(new_exe_path)
        get_library().update_game(wrong_entry)
        correct_entry.record_exe_version(new_exe_path)
        moved = self._rebase_save_paths_to_new_exe(correct_entry, new_exe_path)
        get_library().update_game(correct_entry)
        if moved:
            self._carry_rebased_save_data(correct_entry, new_exe_path, moved)
        get_backup_manager().adopt_backups(
            wrong_entry.id, correct_entry.id, correct_entry.name,
            to_exe_path=correct_entry.exe_path, only_identity_pending=True)
        self._recheck_cloud_after_identity_resolved(correct_entry.id)

    def _on_unknown_game(self, name: str, exe_path: str):
        """Unknown process started: check for cloud saves first; fall back to add-to-library."""
        if get_library().knows_exe(exe_path):
            return
        config = get_config()
        suppressed_apps = config.get("suppressed_overlay_apps", [])
        if exe_path in suppressed_apps:
            return
        from core.exe_stems import same_unreal_install
        if any(same_unreal_install(exe_path, s) for s in suppressed_apps):
            logger.info(f"{exe_path} belongs to a game that was answered \"don't show again\" - not announced")
            return
        # An Unreal Engine game is two programs - the launcher in its install folder and the packaged
        # binary three folders down - that start together, and each used to be announced as a game of
        # its own. If the library already has one of them, this is that game; if one was announced this
        # session, it speaks for the install, and this one is only remembered (the hotkey can still add
        # the one that owns the window).
        if any(g.exe_path and same_unreal_install(exe_path, g.exe_path) for g in get_library().all_games()):
            logger.info(f"{exe_path} belongs to a game already in the library - not announced separately")
            return
        if any(same_unreal_install(exe_path, other) for other in self._session_shown_exes):
            self._pending_unknown[exe_path] = name
            logger.info(f"{exe_path} belongs to an install already announced - not announced separately")
            return
        # Any other game that is a launcher and the program it starts: related by the process tree and the install folder
        # (core.monitor.ProcessMonitor._related_program). The one announced first speaks for the game.
        try:
            from core.monitor import get_monitor
            related = get_monitor().related_programs(exe_path)
        except Exception:
            related = set()
        if related and any(r in self._session_shown_exes or get_library().knows_exe(r) for r in related):
            self._pending_unknown[exe_path] = name
            logger.info(f"{exe_path} is another program of a game already announced or in the library - not announced separately")
            return
        # Session map first: even with the live popup off, the hotkey must
        # still be able to offer "add this" for the unknown process in the
        # foreground. The persisted queue is a separate concern.
        self._pending_unknown[exe_path] = name
        if not config.get("show_overlay_on_unknown", True):
            return
        # History + badge only while the feature is on — with it off the
        # hotkey must not resurface a queue of silenced detections.
        from ui.unknown_history import record_unknown_game
        record_unknown_game(name, exe_path)
        if exe_path in self._session_shown_exes:
            return
        self._session_shown_exes.add(exe_path)
        self._overlay_shown_exes.add(exe_path)

        # Announced NOW. The cloud lookup below takes as long as the network
        # does (it used to run first, and the notification waited for it — the
        # Overview's carousel, fed by the record above, had shown the game
        # long before). If the lookup does find saves, the prompt is upgraded
        # when the result arrives (see _process_cloud_found_unknown).
        if self._overlay:
            self._overlay.show_game_detected(name, exe_path)
        from sync import get_orchestrator
        if get_orchestrator().is_online():
            self._check_provider_for_unknown_game(name, exe_path)


    def _check_provider_for_unknown_game(self, name: str, exe_path: str):
        """Background: look for cloud saves matching this unknown game's predicted folder."""
        import threading

        def _bg():
            cloud_meta = None   # None → no cloud saves; {"folders": [...]} otherwise
            try:
                from sync import get_orchestrator
                from core.constants import get_folder_name_for_save
                orch = get_orchestrator()
                if orch.is_online():
                    provider = orch.provider
                    if provider:
                        folder = get_folder_name_for_save(name, exe_path, "")
                        # If a DIFFERENT game already in the library occupies this
                        # name-derived folder, cloud saves found there are THAT
                        # game's: this unknown game (different exe) gets a numeric
                        # suffix on add, so its own cloud folder is empty — don't
                        # mis-attribute the other game's saves to it.
                        from core.library import get_library
                        if not get_library().folder_name_in_use_by_other(folder, ""):
                            # Every cloud folder sharing this base name (Alpha,
                            # Alpha_2, …). 1 → normal prompt; 2+ → a real conflict.
                            candidates = self._same_name_cloud_copies(orch, folder, name)
                            if candidates:
                                cloud_meta = {"folders": candidates}
            except Exception:
                pass
            with self._cloud_found_lock:
                self._pending_cloud_found.append((name, exe_path, cloud_meta))
            from PySide6.QtCore import QMetaObject, Qt
            try:
                QMetaObject.invokeMethod(
                    self, "_process_cloud_found_unknown",
                    Qt.ConnectionType.QueuedConnection,
                )
            except RuntimeError:
                pass

        threading.Thread(target=_bg, daemon=True).start()



    def _add_and_download_unknown(self, exe_path: str, force_folder_name: str = ""):
        """Add an unknown game then pull its cloud saves (add → sync down →
        restore latest). *force_folder_name* pins the folder to download from
        when the user picked a specific cloud copy."""
        self._auto_add_game_from_overlay(exe_path, force_folder_name=force_folder_name)
        # The user just answered the cloud question, so the launch-flow cloud
        # check that fires right after the add must not re-prompt.
        _added = get_library().get_by_exe(exe_path)
        if _added:
            self._suppress_cloud_prompt_once.add(_added.id)

        def _deferred_sync_and_restore(exe=exe_path):
            entry = get_library().get_by_exe(exe)
            if not entry:
                return
            orch = get_orchestrator()

            def _on_sync_done(game_id: str, result):
                if game_id != entry.id:
                    return
                try:
                    orch.sync_finished.disconnect(_on_sync_done)
                except RuntimeError:
                    pass
                from PySide6.QtCore import QTimer
                QTimer.singleShot(300, lambda: self._restore_after_cloud_download(entry.id))

            orch.sync_finished.connect(_on_sync_done)
            orch.sync_game(
                entry.id, entry.name, entry.save_paths,
                direction="down", exe_path=entry.exe_path,
                computed_folder_name=entry.computed_folder_name,
                name_history=list(entry.name_history),
            )

        from PySide6.QtCore import QTimer
        QTimer.singleShot(1500, _deferred_sync_and_restore)

    def _claim_unique_cloud_folder(self, entry) -> bool:
        """Move an ALREADY-ADDED game onto its own cloud-unique folder.

        The library counterpart of _add_homonym_unknown: the cloud folder this
        game's title resolves to turns out to hold a same-titled DIFFERENT
        game (uploaded from another machine), so syncing into it would mix two
        games' saves. The game keeps its saves and history and simply stops
        aiming at that folder.

        The old folder is deliberately NOT recorded in folder_history: that
        history means "a folder that used to be mine", and the whole point
        here is that it never was — the migration paths would otherwise walk
        back into the other game's folder later.

        Returns True when the folder actually changed.
        """
        from sync import get_orchestrator
        from core.constants import get_folder_name_for_save
        from core.backup import get_backup_manager
        base = entry.computed_folder_name or get_folder_name_for_save(
            entry.name, entry.exe_path, entry.id)
        unique = get_orchestrator().cloud_unique_folder(base, exclude_id=entry.id)
        if not unique or unique == base:
            logger.info(f"{entry.name!r}: no same-name cloud folder to step "
                        f"aside from ({base!r} is already unique)")
            return False
        # Local backups move first: the entry must never point at a folder
        # whose zips are still elsewhere.
        get_backup_manager().relocate_game_backups(entry.id, base, unique)
        updated = get_library().update_game_fields(
            entry.id, computed_folder_name=unique) or entry
        # One-shot, not the permanent per-game mute: only the next launch check
        # needs covering (it can run before the upload below lands and lifts
        # local_only). Silencing the game forever would also hide a later,
        # legitimate "cloud has saves, you have none" for its own folder.
        self._suppress_cloud_prompt_once.add(updated.id)
        logger.info(f"{updated.name!r} declared a homonym of the cloud folder "
                    f"{base!r} — now syncing to {unique!r}")
        # Upload into the (empty) new folder so the game leaves local_only and
        # is no longer asked to reconcile with a folder that isn't its own.
        get_orchestrator().sync_game(
            updated.id, updated.name, updated.save_paths,
            exe_path=updated.exe_path, direction="up",
            computed_folder_name=unique,
            name_history=list(updated.name_history),
        )
        return True

    def _add_homonym_unknown(self, exe_path: str, detected_name: str):
        """Add a same-name-but-different game with its OWN cloud-unique folder
        (unique vs local library AND cloud), so its future sync creates a
        distinct folder instead of contaminating the other game's — and don't
        download anything. Used by the homonym choice and by keep-local in a
        known-conflict (State B) prompt."""
        from sync import get_orchestrator
        from core.constants import get_folder_name_for_save
        base = get_folder_name_for_save(detected_name, exe_path, "")
        unique = get_orchestrator().cloud_unique_folder(base)
        # force_local_wins is belt-and-suspenders: the unique folder is empty on
        # the cloud, so "up" just uploads — but if anything ever landed there,
        # the user's local still wins rather than being overwritten.
        self._auto_add_game_from_overlay(exe_path, force_folder_name=unique, force_local_wins=True)
        _added = get_library().get_by_exe(exe_path)
        if _added:
            self._suppress_cloud_prompt_once.add(_added.id)
            self._persist_cloud_no_local_decline(_added.id, _added.name)



    def _track_scan_dialog(self, dlg):
        """Remember the open auto-scan dialog so freshly live-detected paths
        can be pushed into it while it stays open (cleared on destroy)."""
        if dlg is None:
            return
        self._live_scan_dlg = dlg
        dlg.destroyed.connect(lambda *_: setattr(self, "_live_scan_dlg", None))

    def _push_paths_to_open_scan_dialog(self, game_id: str, paths: list[str]):
        """Feed live-detected paths into the auto-scan dialog if one is open
        for this game — the panel keeps emitting live detections while open."""
        dlg = self._live_scan_dlg
        if dlg is None or not paths:
            return
        try:
            entry = get_library().get_by_id(game_id)
            dlg.push_live_paths(game_id, entry.name if entry else "", paths)
        except RuntimeError:
            self._live_scan_dlg = None   # C++ side already deleted

    def _check_auto_scan_for_game(self, entry: GameEntry):
        """Show save-path confirmation dialog at game exit — only when needed.

        Shows the dialog ONLY when:
        A) Game was auto-added (requires_confirmation=True) AND has no confirmed paths yet.
        B) Live tracking found genuinely NEW paths not already in entry.save_paths.

        Never shows:
        - When all live-tracked paths already match confirmed save_paths.
        - When auto_scan_on_exit is disabled.
        - When the game entry is suppressed.
        - When the dialog was already shown this session for this game.
        """
        config = get_config()

        if not config.get("auto_scan_on_exit", True):
            return

        if entry.suppressed_overlay:
            return

        # Guard: never show twice per session for the same game
        already_shown = getattr(self, '_scan_dialog_shown_this_session', set())
        if entry.id in already_shown:
            return

        # Collect live-detected paths (pop from pending — one shot)
        pre_scanned_paths: list[str] = self._pending_auto_scans.pop(entry.id, [])

        # ── Decide whether we need to show the dialog ──────────────────────────

        confirmed_paths = set(entry.save_paths or [])

        # Case A: game was auto-added, has unconfirmed paths, or has empty save_paths
        needs_first_confirmation = (
            entry.requires_confirmation
            or not entry.save_paths_confirmed
            or not entry.save_paths
        )

        # Case B: live tracking found paths not yet in confirmed list.
        from ui.dialogs.auto_scan_dialog import filter_uncovered_paths
        new_paths = filter_uncovered_paths(pre_scanned_paths, list(confirmed_paths))
        has_new_paths = bool(new_paths)

        if not needs_first_confirmation and not has_new_paths:
            # Nothing genuinely new — skip the dialog entirely
            logger.debug(
                f"_check_auto_scan: skipping for {entry.name!r} "
                f"(confirmed={entry.save_paths_confirmed}, "
                f"new_paths={has_new_paths}, pre_scanned={len(pre_scanned_paths)})"
            )
            return

        # Per-game "don't show again": the user opted this game out of the
        # at-exit confirmation dialog — discard whatever was found, without
        # touching save_paths.
        per_game_skip: dict = config.get("scan_auto_accept_games", {})
        if per_game_skip.get(entry.id):
            logger.info(
                f"Discarding {len(new_paths)} detected path(s) for {entry.name!r} "
                f"(per-game 'don't show again')"
            )
            try:
                get_backup_manager().discard_pre_confirmation_backups(entry.id)
            except Exception as e:
                logger.warning(
                    f"Could not discard pre-confirmation backups for {entry.name}: {e}")
            return

        # ── Build paths to show in the dialog ─────────────────────────────────
        if needs_first_confirmation:
            if pre_scanned_paths and not new_paths:
                logger.info(
                    f"_check_auto_scan: all {len(pre_scanned_paths)} paths already "
                    f"confirmed for {entry.name!r} — confirming silently"
                )
                get_library().update_game_fields(
                    entry.id,
                    save_paths_confirmed=True,
                    requires_confirmation=False,
                )
                try:
                    get_backup_manager().promote_pre_confirmation_backups(
                        entry.id, note=t('main.auto_in_game'))
                except Exception as e:
                    logger.warning(
                        f"Could not promote pre-confirmation backups for {entry.name}: {e}")
                self._update_sidebar_status()
                return
            paths_to_show = pre_scanned_paths or list(confirmed_paths)
        else:
            paths_to_show = new_paths

        # Final gate: only paths with actually-selectable content justify a
        # dialog. If no pre-scanned paths exist but first confirmation is needed,
        # open the auto-scan dialog to scan and discover paths.
        try:
            from ui.dialogs.auto_scan_dialog import filter_selectable_paths
            paths_to_show = filter_selectable_paths(entry.id, paths_to_show)
        except Exception as e:
            logger.debug(f"_check_auto_scan: selectable filter failed: {e}")

        if not paths_to_show:
            logger.debug(
                f"_check_auto_scan: no selectable paths for {entry.name!r} — skipping dialog"
            )
            return

        # A name-similarity match still unresolved from this same session
        # (see show_path_changed's alternates) gets one more natural chance
        # to be settled here — the whole session has been observed by now,
        # a better moment to ask than mid-game. Any key for this game with
        # alternates still attached qualifies; there is realistically at
        # most one per session. Falls back to whatever the identity-pending
        # backups themselves recorded (BackupManager.identity_pending_info)
        # when this session's own in-memory pending dict has nothing — the
        # SAME still-unresolved mystery from a session that ended in an
        # earlier run of the app, replaying the exe that matched it before,
        # which produces no NEW show_path_changed event to repopulate it.
        identity_exe, identity_alternates = "", []
        for (pid, pexe), (_pname, palts) in self._pending_path_changed.items():
            if pid == entry.id and palts:
                identity_exe, identity_alternates = pexe, palts
                break
        if not identity_alternates:
            identity_exe, identity_alternates = get_backup_manager().identity_pending_info(entry.id)

        try:
            dlg = show_auto_scan_dialog(
                self,
                paths_to_show,
                game_id=entry.id,
                identity_new_exe_path=identity_exe,
                identity_alternates=identity_alternates,
            )
            if dlg and identity_alternates:
                self._wire_identity_choice(dlg)
            self._track_scan_dialog(dlg)
        except Exception as e:
            logger.error(f"Auto-scan dialog error: {e}")

    def _wire_identity_choice(self, dlg) -> None:
        """Connect a panel's "is this actually X?" answer, once. A panel already open for the game is brought
        back by a second route rather than opened again (see show_auto_scan_dialog), and connected twice the
        answer would be applied twice."""
        if dlg is None or getattr(dlg, "_identity_wired", False):
            return
        dlg.identity_choice.connect(self._on_identity_choice_from_scan)
        dlg._identity_wired = True

    def _on_identity_choice_from_scan(self, game_id: str, new_exe_path: str, choice: str):
        """Answer to the save-confirm panel's "is this actually X?" banner
        (see AutoScanDialog.show_identity_confirm) — same three outcomes
        show_path_changed's dropdown offers, just answered here instead:
        confirmed as the auto-picked entry, reassigned to a named
        alternate, or split into its own new entry."""
        entry = get_library().get_by_id(game_id)
        if not entry:
            return
        self._pending_path_changed.pop((game_id, new_exe_path), None)
        if choice == "confirm":
            self._apply_path_add_version(entry, new_exe_path)
        elif choice == "different":
            self._apply_path_new_game(entry, new_exe_path)
        else:
            alt_entry = get_library().get_by_id(choice)
            if alt_entry:
                self._apply_path_reassign(entry, alt_entry, new_exe_path)
        self._show_tracking_toast_if_playing(game_id)

    def _update_sidebar_status(self):
        playing = get_monitor().currently_playing()
        if playing:
            fs = scaled(10, self)
            pad_v = scaled(8, self)
            pad_h = scaled(16, self)
            gap = scaled(4, self)
            show_exe_icon(self._sidebar_status_icon, playing[0].exe_path,
                          scaled(14, self), "🎮", self.devicePixelRatioF())
            # The icon takes the left padding the single label used to have,
            # and the name sits a few px after it.
            self._sidebar_status_icon.setStyleSheet(
                f"color: {palette('accent')}; font-size: {fs}px; "
                f"padding: {pad_v}px 0 {pad_v}px {pad_h}px;")
            self._sidebar_status_icon.setVisible(True)
            self._sidebar_status.setText(playing[0].name)
            self._sidebar_status.setStyleSheet(f"color: {palette('accent')}; font-size: {fs}px; padding: {pad_v}px {pad_h}px {pad_v}px {gap}px;")
        else:
            self._sidebar_status_icon.setVisible(False)
            orch = get_orchestrator()
            fs = scaled(10, self)
            pad_v = scaled(8, self)
            pad_h = scaled(16, self)
            if orch.is_online():
                self._sidebar_status.setText(t('main.online'))
                self._sidebar_status.setStyleSheet(f"color: {palette('info')}; font-size: {fs}px; padding: {pad_v}px {pad_h}px;")
            else:
                self._sidebar_status.setText(t('main.offline'))
                self._sidebar_status.setStyleSheet(f"color: {palette('text_muted')}; font-size: {fs}px; padding: {pad_v}px {pad_h}px;")

    # ── Orchestrator ──────────────────────────────────────────────────────────

    def _connect_orchestrator(self):
        orch = get_orchestrator()
        orch.sync_finished.connect(self._on_sync_finished)
        orch.provider_changed.connect(self._update_sidebar_status)
        orch.providers_updated.connect(self._update_sidebar_status)
        orch.conflict_detected.connect(self._on_conflict_detected)
        # Kick the (already background-threaded) provider load promptly — a
        # short settle lets the first paint land, but the old 500 ms was pure
        # artificial delay before the connection even starts.
        QTimer.singleShot(150, self._load_provider_async)



    def _load_provider_async(self):
        """Load all configured sync providers in a background thread."""
        from PySide6.QtCore import QThread, Signal as QSignal

        class _LoadWorker(QThread):
            done = QSignal(dict)  # {pid: bool}
            def run(self_w):
                try:
                    results = get_orchestrator().load_all_providers()
                    self_w.done.emit(results)
                except Exception as e:
                    logger.warning(f"load_all_providers error: {e}")
                    self_w.done.emit({})

        self._provider_load_worker = _LoadWorker()
        self._provider_load_worker.done.connect(self._on_providers_loaded)
        self._provider_load_worker.finished.connect(self._provider_load_worker.deleteLater)
        self._provider_load_worker.start()

    def _on_providers_loaded(self, results: dict):
        """Handle multi-provider load results and schedule reconnect for previously-connected failures."""
        self._update_sidebar_status()
        connected = [p for p, ok in results.items() if ok]
        failed = [p for p, ok in results.items() if not ok]
        if connected:
            logger.info(f"Sync providers connected on startup: {connected}")
        if failed:
            logger.warning(f"Failed to connect providers on startup: {failed}")
            self._status_bar.showMessage(t("sync.startup_reconnect_failed"), 8000)
            # Only auto-reconnect providers that were previously connected successfully
            providers_state = get_config().get("providers_connected", {})
            orch = get_orchestrator()
            for pid in failed:
                if providers_state.get(pid, False):
                    orch._schedule_reconnect(pid)
                else:
                    logger.debug(f"Skipping reconnect for '{pid}' (never connected successfully)")

    def _on_sync_finished(self, game_id: str, result):
        from datetime import datetime
        if getattr(result, "config_declined", False):
            # Not a failure: the other PC merged this game, the player said "not now" (or the card is gone).
            return
        entry = get_library().get_by_id(game_id)
        name = entry.name if entry else ""
        if not name:
            try:
                from core.backup import get_backup_manager
                backs = get_backup_manager().get_backups_for_game(game_id)
                if backs:
                    name = (backs[0].game_name
                            or get_backup_manager()._game_folder_for_entry(backs[0])
                            or "")
            except Exception:
                name = ""
        if not name:
            name = game_id

        in_batch = bool(getattr(get_orchestrator(), "_sync_batch", None))

        # Chain the upload half of a "both" conflict resolution.
        # The download has just finished — now upload local saves.
        pending = getattr(self, '_pending_both_upload', None)
        if pending is not None and pending.id == game_id:
            self._pending_both_upload = None
            if result.success:
                get_orchestrator().sync_game(
                    pending.id, pending.name, pending.save_paths,
                    exe_path=pending.exe_path, direction="up",
                    computed_folder_name=pending.computed_folder_name,
                )

        if result.success:
            # A run that only republished the index (rename, edited note)
            # moved no zip but did publish something — not "unchanged".
            no_changes = (result.files_uploaded == 0 and result.files_downloaded == 0
                         and not result.conflicts
                         and not getattr(result, "index_published", False))
            if entry:
                from datetime import timezone as _tz
                if result.conflicts:
                    get_library().update_game_fields(game_id, sync_status="conflict")
                elif no_changes:
                    # Up 0 / down 0: do NOT stamp last_synced — the library
                    # card and overview "recent activity" would claim a sync
                    # that moved nothing. The sync history log still records
                    # the run. Only clear a stuck pending badge.
                    if entry.sync_status == "pending":
                        get_library().update_game_fields(
                            game_id, sync_status="synced")
                else:
                    from core.backup import get_backup_manager as _gbm
                    recents = _gbm().get_backups_for_game(game_id)
                    synced_hash = (recents[0].cloud_metadata or {}).get("save_hash", "") if recents else ""
                    get_library().update_game_fields(
                        game_id,
                        last_synced=datetime.now(_tz.utc).isoformat(),
                        sync_status="synced",
                        cloud_metadata={**((entry.cloud_metadata or {})), "last_synced_hash": synced_hash},
                    )
            # During Sync Tutti the sidebar notice is the only live UI —
            # per-item status/overlay spam freezes the app on large batches.
            if not in_batch:
                if result.conflicts:
                    self._status_bar.showMessage(
                        t("sync.sync_conflicts", game=name, count=len(result.conflicts)), 8000)
                elif no_changes:
                    self._status_bar.showMessage(
                        t("sync.sync_unchanged", game=name), 4000)
                else:
                    self._status_bar.showMessage(t("sync.sync_success", game=name), 5000)
                    if self._overlay:
                        self._overlay.show_sync_done(name)
                self._update_sidebar_status()
        else:
            if entry:
                get_library().update_game_fields(game_id, sync_status="pending")
            if not in_batch:
                self._status_bar.showMessage(t("sync.sync_error", error=result.message), 8000)
                self._update_sidebar_status()

    # ── Game actions ──────────────────────────────────────────────────────────

    def _on_library_game_added_refresh(self, entry):
        """Library gained a real game — orphan archives wait for launch notify."""
        if entry is None:
            return
        # No silent adopt: matching orphans are offered via the cloud-saves
        # notification on first launch (_check_cloud_on_launch).
        try:
            self._library_page.refresh_styles()
        except Exception:
            pass

    def _show_scan_folder(self):
        """🔍 — scan a folder for installed games, confirm, add.

        Uses show() (not exec) so ✕ can shelve during scan/insert/store —
        same pattern as Aggiunta multipla.
        """
        from ui.dialogs.exe_scan_dialog import ExeScanDialog
        existing = getattr(self, "_exe_scan_dlg", None)
        if existing is not None:
            try:
                existing.unshelve()
                return
            except RuntimeError:
                self._exe_scan_dlg = None
        dlg = ExeScanDialog(self)
        self._exe_scan_dlg = dlg
        dlg.search_requested.connect(self._start_batch_game_search)
        dlg.shelved.connect(lambda: self._on_exe_scan_shelved(dlg))
        dlg.shelve_status.connect(lambda: self._refresh_exe_scan_shelf(dlg))
        dlg.finished.connect(lambda _r: self._on_exe_scan_finished(dlg))
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _refresh_exe_scan_shelf(self, dlg):
        for e in self._shelved_add_entries:
            if e.get("dlg") is not dlg:
                continue
            btn = e.get("btn")
            if btn is None:
                return
            try:
                btn.set_status("running" if dlg.has_shelvable_work() else "done")
                btn.update_label(dlg.shelve_nav_label())
                btn.setToolTip(dlg.shelve_nav_tooltip())
                done, total, _name = dlg.shelve_progress()
                btn.set_progress(done, total)
                self._tick_shelf_cancel(e, dlg.has_shelvable_work())
            except RuntimeError:
                pass
            return

    def _on_exe_scan_shelved(self, dlg):
        entry = None
        for e in self._shelved_add_entries:
            if e.get("dlg") is dlg:
                entry = e
                break
        if entry is None:
            btn = NavButton(t("exe_scan.shelved_nav"), "🔍")
            btn.clicked.connect(lambda _=False, d=dlg: self._resurrect_exe_scan(d))
            self._shelved_adds_layout.addWidget(btn)
            entry = {"dlg": dlg, "btn": btn, "kind": "exe_scan"}
            self._shelved_add_entries.append(entry)
            self._attach_shelf_cancel(entry, dlg)
            self._shelved_adds_host.setVisible(True)
        self._refresh_exe_scan_shelf(dlg)
        QTimer.singleShot(0, lambda d=dlg: self._clear_phantom_add_game_modal(d))

    def _resurrect_exe_scan(self, dlg):
        try:
            dlg.unshelve()
        except RuntimeError:
            pass

    def _on_exe_scan_finished(self, dlg):
        if getattr(self, "_exe_scan_dlg", None) is dlg:
            self._exe_scan_dlg = None
        if getattr(dlg, "added_entries", None):
            try:
                self._library_page._load_library()
            except Exception:
                pass
            try:
                self._backups_page._load_games()
                self._backups_page._refresh_list()
            except Exception:
                pass
        keep = []
        for e in self._shelved_add_entries:
            if e.get("dlg") is dlg:
                self._drop_shelf_entry(e)
            else:
                keep.append(e)
        self._shelved_add_entries = keep
        self._shelved_adds_host.setVisible(bool(keep))
        from ui.helpers import trim_process_memory
        QTimer.singleShot(300, trim_process_memory)

    def _start_batch_game_search(
        self,
        game_ids,
        *,
        prior_done: int = 0,
        prior_matched: int = 0,
        prior_completed_ids: list | None = None,
        approved: bool = False,
    ):
        """Kick off the opt-in web-search pass over freshly added games. *approved*: the panel's "Verify manually"
        (pages behind an anti-bot check through the browser this time).

        Opens the detail panel by default (same expectation as before). The
        sidebar bar tracks progress in parallel; the panel only stays hidden
        if the user already minimised it during this run.
        """
        if not game_ids:
            return
        runner = self._game_search_runner()
        if runner.running:
            # Already going — reopen only if the user has not minimised.
            self._ensure_game_search_panel(
                show=not getattr(self, "_search_user_minimized", False))
            return
        if runner.start(
            list(game_ids),
            prior_done=prior_done,
            prior_matched=prior_matched,
            prior_total=len(game_ids) + max(0, int(prior_done)),
            prior_completed_ids=prior_completed_ids,
            approved=approved,
        ):
            self._search_user_minimized = False
            self._search_batch_notice.begin(
                t("batch.search_label"), runner.total)
            if prior_done:
                self._search_batch_notice.update_progress(
                    prior_done, runner.total, "")
            self._search_batch_notice.setToolTip(
                t("game_search.sidebar_tooltip_running"))
            self._ensure_game_search_panel(show=True)

    def _game_search_runner(self):
        runner = getattr(self, "_search_runner", None)
        if runner is None:
            from ui.game_search_runner import GameSearchRunner
            runner = GameSearchRunner(self)
            runner.progress.connect(self._on_search_batch_progress)
            runner.finished.connect(self._on_batch_search_finished)
            self._search_runner = runner
        return runner

    def _on_search_batch_progress(self, done: int, total: int, name: str):
        self._search_batch_notice.update_progress(done, total, name or "")

    def _on_search_panel_minimized(self):
        self._search_user_minimized = True

    def _ensure_game_search_panel(self, *, show: bool):
        runner = self._game_search_runner()
        if not runner.has_run:
            return
        panel = getattr(self, "_search_panel", None)
        if panel is not None:
            try:
                if show:
                    self._search_user_minimized = False
                    panel.show()
                    panel.raise_()
                    panel.activateWindow()
                return
            except RuntimeError:
                self._search_panel = None
        from ui.dialogs.game_search_panel import GameSearchPanel
        panel = GameSearchPanel(runner, self)
        panel.dismissed.connect(self._on_batch_search_dismissed)
        panel.minimized.connect(self._on_search_panel_minimized)
        # ("Verify manually" at the end of a run: those titles again, their walls through the browser)
        panel.manual_check_requested.connect(lambda ids: self._start_batch_game_search(ids, approved=True))
        self._search_panel = panel
        if show:
            self._search_user_minimized = False
            panel.show()
        else:
            panel.hide()

    def _show_game_search_panel(self):
        """Open (or re-show) the batch-search panel from the sidebar notice."""
        self._search_batch_notice.stop_auto_hide()
        self._search_user_minimized = False
        self._ensure_game_search_panel(show=True)

    def _on_batch_search_finished(self, matched: int, total: int, cancelled: bool):
        # Refresh the library so newly fetched covers and metadata show up.
        try:
            self._library_page._load_library()
        except Exception:
            logger.debug("Library refresh after batch search failed", exc_info=True)
        msg = t(
            "batch.search_done_cancelled" if cancelled else "batch.search_done",
            matched=matched, total=total,
        )
        # Stay a bit so the user can open the log; auto-hide if ignored.
        self._search_batch_notice.finish(msg, hide_after_ms=12000)
        self._search_batch_notice.setToolTip(
            t("game_search.nav_tooltip_failed" if cancelled
              else "game_search.nav_tooltip_done"))
        from ui.helpers import trim_process_memory
        QTimer.singleShot(400, trim_process_memory)

    def _on_batch_search_dismissed(self):
        """The user closed a finished run: retire it, so the sidebar entry
        doesn't linger pointing at a search nobody is waiting on any more."""
        self._search_panel = None
        self._search_batch_notice.stop_auto_hide()
        self._search_batch_notice.hide()
        runner = getattr(self, "_search_runner", None)
        if runner is not None and not runner.running:
            self._search_runner = None

    def _show_add_game(self, name: str = "", exe_path: str = ""):
        # Never steal focus back to a different shelved card — open a new one.
        # Construct shell on the next tick; sections fill async inside the dialog.
        from PySide6.QtCore import QTimer
        QTimer.singleShot(0, lambda: self._open_add_game_dialog(name, exe_path))

    def _open_add_game_dialog(self, name: str = "", exe_path: str = ""):
        entry = None
        exact_exe_match = False
        alt_entries = []
        if exe_path:
            entry = get_library().get_by_exe(exe_path)
            exact_exe_match = entry is not None
        if entry is None and name:
            from core.constants import names_probably_same_game
            for g in get_library().all_games():
                if names_probably_same_game(g.name, name):
                    if entry is None:
                        entry = g
                    else:
                        alt_entries.append(g)

        if entry is not None and not exact_exe_match and exe_path:
            # A NAME match, not an exe-path match: this exe is genuinely
            # new to that entry — likely a different install/version of
            # the same game (drag-and-drop, manual browse), same shape of
            # situation core.monitor already handles for a game caught
            # RUNNING from an unfamiliar path. Handed to that exact same
            # "add version / overwrite / split into a new entry" system
            # (see _on_game_path_changed) instead of a second, separate
            # decision UI: registers the new path as a tracked version
            # immediately — that system's own default, not gating this on
            # the overlay being answered — then shows the SAME overlay to
            # refine or split it off. Nothing left for THIS flow to do;
            # no AddGameDialog opens for this branch at all.
            entry.record_exe_version(exe_path)
            get_library().update_game(entry)
            self._on_game_path_changed(entry, exe_path, [g.id for g in alt_entries])
            return

        if entry is not None:
            dlg = AddGameDialog(entry=entry, parent=self)
        else:
            dlg = AddGameDialog(name=name, exe_path=exe_path, parent=self)
            # A new game (Add game, or an executable / a folder dropped on the Library): the Library turns to
            # Installed, where its card is - not for an edit, which this same dialog also saves with game_added.
            dlg.game_added.connect(lambda _e: self._library_page.show_installed())

        def _on_added(entry):
            self._session_shown_exes.discard(entry.exe_path)
            self._overlay_shown_exes.discard(entry.exe_path)
            self._exit_dialog_shown_exes.discard(entry.exe_path)
            self._pending_unknown.pop(entry.exe_path, None)

        dlg.game_added.connect(_on_added)
        self._wire_add_game_shelve(dlg)
        # show_and_build — shell immediately, form sections + populate in chunks
        # (not exec()/open(): exec nests a loop; open() fights shelving).
        dlg.show_and_build()

    def _wire_add_game_shelve(self, dlg: AddGameDialog):
        """Keep a shelved Add/Edit dialog alive and reachable from the sidebar."""
        dlg.shelved.connect(lambda d=dlg: self._on_add_game_shelved(d))
        dlg.background_idle.connect(lambda d=dlg: self._on_add_game_background_idle(d))
        dlg.background_status_changed.connect(
            lambda status, d=dlg: self._on_add_game_bg_status(d, status))
        dlg.game_added.connect(self._on_game_saved_from_dialog)
        dlg.pictures_detached.connect(self._on_pictures_detached)
        # Save paths / unticked folders or files / install changed by the edit:
        # the new configuration is backed up now (see on_game_config_changed).
        dlg.config_changed.connect(self.on_game_config_changed)
        # A new title, or the game's details: sent on, instead of left waiting (see below).
        dlg.details_changed.connect(self._on_game_details_changed)
        dlg.finished.connect(lambda _r, d=dlg: self._on_add_game_dialog_finished(d))

    @Slot(object)
    def _on_pictures_detached(self, late):
        """Save did not wait for some pictures: they finish without the dialog (see
        LatePictures). The dialog is gone by then, so it is here that the person
        learns if a picture never made it."""
        late.finished.connect(self._on_late_pictures_finished)

    @Slot(object)
    def _on_late_pictures_finished(self, late):
        from ui.helpers import trim_process_memory
        QTimer.singleShot(250, trim_process_memory)
        if not late.failed:
            return
        msg = t("add_game.images_late_failed", failed=late.failed,
                total=late.total, name=late.name)
        self._status_bar.showMessage(msg, 15000)
        try:
            if self._tray is not None and not self.isActiveWindow():
                self._tray.showMessage(t("app.name"), msg, self._tray.icon(), 8000)
        except Exception:
            logger.debug("Could not raise a tray notice for pictures", exc_info=True)

    def _on_game_saved_from_dialog(self, entry):
        """React immediately if an active game's backup settings or paths are edited while playing."""
        if not entry:
            return
        playing_ids = {e.id for e in get_monitor().currently_playing()}
        if entry.id in playing_ids:
            if not entry.auto_backup_enabled:
                self._stop_ingame_backup_timer(entry.id)
                logger.info(f"In-game backup timer stopped for {entry.name} (auto backup disabled in settings)")
            else:
                self._start_ingame_backup_timer(entry)
                logger.info(f"In-game backup timer updated for {entry.name} (interval={entry.backup_interval_sec}s)")

    # ── Stopping put-away work from the sidebar ──────────────────────────────

    def _attach_shelf_cancel(self, entry: dict, dlg):
        """Give a sidebar notice its own "stop this" button, just below it.

        Every notice gets one, whatever put it there: work the user cannot
        see is exactly the work they have no other way to call off, and
        fetching a panel back just to press its Cancel is a detour.
        """
        if entry.get("cancel") is not None:
            return
        btn = entry.get("btn")
        cancel = ShelfCancelButton(self._shelved_adds_host)
        cancel.clicked.connect(lambda _=False, d=dlg: self._confirm_shelf_cancel(d))
        at = self._shelved_adds_layout.indexOf(btn) if btn is not None else -1
        if at < 0:
            self._shelved_adds_layout.addWidget(cancel)
        else:
            self._shelved_adds_layout.insertWidget(at + 1, cancel)
        entry["cancel"] = cancel

    def _tick_shelf_cancel(self, entry: dict, running: bool):
        cancel = entry.get("cancel")
        if cancel is not None:
            try:
                cancel.watch(bool(running))
            except RuntimeError:
                pass

    def _confirm_shelf_cancel(self, dlg):
        """Ask, then stop. Half a batch stored is not something to undo by
        accident, and the button sits one press away from a notice the user
        reaches for to OPEN the thing."""
        reply = question_window_modal(
            self, t("common.cancel_work_title"), t("common.cancel_work_body"))
        if reply != QMessageBox.StandardButton.Yes:
            return
        for name in ("_on_cancel_clicked", "cancel_background_work"):
            fn = getattr(dlg, name, None)
            if callable(fn):
                try:
                    fn()
                except RuntimeError:
                    pass
                return
        logger.debug("Shelved dialog %s offers no way to stop", type(dlg).__name__)

    def _drop_shelf_entry(self, entry: dict):
        """Take a notice and its button off the sidebar together."""
        for key in ("btn", "cancel"):
            w = entry.get(key)
            if w is None:
                continue
            try:
                self._shelved_adds_layout.removeWidget(w)
                w.deleteLater()
            except RuntimeError:
                pass

    def _shelved_entry_for(self, dlg) -> dict | None:
        for entry in self._shelved_add_entries:
            if entry.get("dlg") is dlg:
                return entry
        return None

    def _on_add_game_shelved(self, dlg):
        entry = self._shelved_entry_for(dlg)
        if entry is None:
            btn = NavButton(t("add_game.shelved_nav"), "📋")
            btn.clicked.connect(lambda _=False, d=dlg: self._resurrect_shelved_add_game(d))
            self._shelved_adds_layout.addWidget(btn)
            entry = {"dlg": dlg, "btn": btn}
            self._shelved_add_entries.append(entry)
            self._attach_shelf_cancel(entry, dlg)
            self._shelved_adds_host.setVisible(True)
        try:
            status = dlg._bg_notice_status or (
                "running" if dlg._has_shelvable_work() else "done")
        except RuntimeError:
            status = "running"
        entry["btn"].set_status(status)
        self._tick_shelf_cancel(entry, status == "running")
        self._sync_add_dlg_nav_tip(dlg)
        # Next tick: clear any phantom modal still grabbing the main window.
        QTimer.singleShot(0, lambda d=dlg: self._clear_phantom_add_game_modal(d))

    def _clear_phantom_add_game_modal(self, dlg=None):
        """If a shelved (hidden) Add/Edit is still Qt's active modal widget,
        force NonModal so the library stays clickable."""
        targets = [dlg] if dlg is not None else [
            e["dlg"] for e in self._shelved_add_entries]
        for d in targets:
            if d is None:
                continue
            try:
                if d.isVisible():
                    continue
                modal = QApplication.activeModalWidget()
                if modal is d or d.isModal():
                    d.setWindowModality(Qt.WindowModality.NonModal)
            except RuntimeError:
                pass

    def _on_add_game_background_idle(self, dlg=None):
        self._sync_add_dlg_nav_tip(dlg)

    def _on_add_game_bg_status(self, dlg, status: str):
        entry = self._shelved_entry_for(dlg)
        if entry is None:
            # Still visible (not shelved yet) — ignore sidebar updates.
            return
        entry["btn"].set_status(status or "")
        self._sync_add_dlg_nav_tip(dlg)

    def _sync_add_dlg_nav_tip(self, dlg=None):
        targets = (
            [self._shelved_entry_for(dlg)] if dlg is not None
            else list(self._shelved_add_entries)
        )
        for entry in targets:
            if not entry:
                continue
            d, btn = entry.get("dlg"), entry.get("btn")
            if d is None or btn is None:
                continue
            try:
                btn.update_label(d.shelve_nav_label())
                btn.setToolTip(d.shelve_nav_tooltip())
            except RuntimeError:
                continue

    def _resurrect_shelved_add_game(self, dlg=None) -> bool:
        """Re-show a shelved Add/Edit. If *dlg* is None, re-show the first."""
        if dlg is None:
            if not self._shelved_add_entries:
                return False
            dlg = self._shelved_add_entries[0]["dlg"]
        try:
            dlg.unshelve()
            return True
        except RuntimeError:
            self._remove_shelved_add_entry(dlg)
            return False

    def resurrect_shelved_add_for_entry(self, entry_id: str, archived: bool = False):
        """Re-show the shelved edit for *entry_id*, or None if none. *archived*: the edit of a not installed
        game's card (core.archive_games) - kept apart from a library edit of the same id, whose Save goes to the
        library: one brought back for the other would save to the wrong place."""
        if not entry_id:
            return None
        for entry in list(self._shelved_add_entries):
            d = entry.get("dlg")
            try:
                ed = getattr(d, "_editing_entry", None)
                if (ed is not None and ed.id == entry_id
                        and (getattr(d, "_archived", None) is not None) == archived):
                    d.unshelve()
                    return d
            except RuntimeError:
                self._remove_shelved_add_entry(d)
        return None

    def _remove_shelved_add_entry(self, dlg):
        entry = self._shelved_entry_for(dlg)
        if entry is None:
            return
        self._shelved_add_entries.remove(entry)
        btn = entry.get("btn")
        if btn is not None:
            self._shelved_adds_layout.removeWidget(btn)
            btn.deleteLater()
        self._shelved_adds_host.setVisible(bool(self._shelved_add_entries))

    def _on_add_game_dialog_finished(self, dlg):
        self._remove_shelved_add_entry(dlg)
        # Accept/reject tear the dialog down for real; without this the
        # Add/Edit dialog (and every pixmap it decoded) stays alive as a
        # hidden child of the main window — one stack of RAM per card opened.
        # (Pictures still coming at Save do not need it: see _on_pictures_detached.)
        dlg.deleteLater()
        from ui.helpers import trim_process_memory
        QTimer.singleShot(250, trim_process_memory)

    def _start_backup_all(self, game_ids=None, force_full: bool = False,
                          source: str = "overview", then_sync: bool = False):
        """Enqueue Backup Tutti with sidebar progress and disk resume state."""
        from datetime import datetime, timezone
        from core.concurrency import backup_max_inflight, log_limits
        from core import pending_batch_jobs as _pbj

        if game_ids is None:
            game_ids = [g.id for g in get_library().all_games() if g.save_paths]
            game_ids += get_backup_manager().backupable_archive_ids()
        ids = [gid for gid in game_ids if gid]
        if not ids:
            return
        log_limits()
        self._backup_max_inflight = backup_max_inflight()
        completed: list[str] = []
        self._backup_batch = {
            "pending_ids": list(ids),
            "completed_ids": completed,
            "force": bool(force_full),
            "started_at": datetime.now(timezone.utc).isoformat(),
            "source": source or "overview",
            "total": len(ids),
            # Genuinely NEW backups (dedup-skipped games must not inflate the
            # completion message: 21 checked ≠ 21 created).
            "created_ids": [],
            # "Sync everything" runs this batch first, so what goes up is
            # what is on disk now rather than whatever was last backed up.
            "then_sync": bool(then_sync),
        }
        # Suppress per-game library/overview rebuilds until the batch ends.
        get_library().begin_bulk()
        _pbj.set_job(_pbj.KEY_BACKUP_ALL, {
            "pending_ids": list(ids),
            "completed_ids": [],
            "force": bool(force_full),
            "started_at": self._backup_batch["started_at"],
            "source": source or "overview",
        })
        self._backup_batch_notice.begin(
            t("batch.backup_label"), len(ids), self._batch_item_name(ids[0]))
        self._backup_batch_notice.set_cancel(
            t("common.cancel"), self._cancel_backup_batch, min_seconds=30)
        for gid in ids:
            self._enqueue_backup(gid, force_full=force_full, silent=True,
                                part_of_batch=True, check_unbacked=True)
        self._pump_backup_queue()

    def _cancel_backup_batch(self):
        """Cancel the running backup batch: drain the queue and finish inflight."""
        with self._backup_lock:
            self._backup_job_queue.clear()
            self._backup_queued.clear()
        logger.info("Backup batch cancelled by user")
        if self._backup_batch:
            # Let _finish_backup_job see an empty pending list so it wraps up.
            self._backup_batch["pending_ids"] = []

    def _enqueue_backup(self, game_id: str, force_full: bool = False,
                        silent: bool = False, part_of_batch: bool = False,
                        check_unbacked: bool = False, notif_gated: bool = False,
                        config_changed: bool = False, exit_backup: bool = False):
        if not game_id:
            return
        with self._backup_lock:
            if game_id in self._backup_inflight or game_id in self._backup_queued:
                if exit_backup:
                    # Not dropped like any other duplicate request: the one
                    # already running (the in-game timer, say) started BEFORE
                    # the game closed and may have missed its last writes.
                    # Re-run as soon as it finishes (see _finish_backup_job).
                    if game_id in self._backup_inflight:
                        self._exit_backup_rerun.add(game_id)
                    # One that is still only queued has not started, so it
                    # will see the game as it is now: no re-run needed, but
                    # it becomes the exit backup — with an exit backup's
                    # flags, not those of whatever queued it (a manual or
                    # Backup-all job carries check_unbacked, which would hold
                    # this very session back as "unbacked" instead of
                    # writing it).
                    for _j in self._backup_job_queue:
                        if _j["game_id"] == game_id:
                            _j["exit_backup"] = True
                            _j["notif_gated"] = True
                            _j["check_unbacked"] = False
                return
            self._backup_queued.add(game_id)
            if not part_of_batch:
                # Who asked, in one line: force means "keep what is on disk"
                # (the unbacked prompt's answer), notif_gated the exit backup,
                # config_changed an edit — the rest is a manual Backup Now.
                logger.info(f"Backup queued for {game_id[:8]}: force={bool(force_full)} "
                            f"notif_gated={bool(notif_gated)} "
                            f"config_changed={bool(config_changed)} "
                            f"check_unbacked={bool(check_unbacked)}")
            self._backup_job_queue.append({
                "game_id": game_id,
                "force": bool(force_full),
                "silent": bool(silent),
                "batch": bool(part_of_batch),
                # True only for a user-initiated backup outside an active
                # session (manual "Backup Now", Backup Tutti) — see
                # create_backup's check_unbacked. The in-game timer and the
                # exit backup never set this: they ARE the thing that would
                # have tracked new content happening, so it's never a risk
                # there and must never be held back.
                "check_unbacked": bool(check_unbacked),
                # True for the reactive backup_during_game path and the exit
                # backup — the two automatic triggers that, while a launch
                # regression/unbacked warning sits unanswered, must still
                # write (never skip outright) but only as a temporary
                # pre_confirmation backup — see _run_backup_job.
                "notif_gated": bool(notif_gated),
                # The backup of a game whose save paths / exclusions / install
                # just changed — see create_backup's config_changed.
                "config_changed": bool(config_changed),
                # The backup taken because the game just closed — the last
                # chance to capture the session, so create_backup's 30 s
                # debounce does not apply to it.
                "exit_backup": bool(exit_backup),
            })

    def _pump_backup_queue(self):
        from core.concurrency import backup_max_inflight
        # Asked again on every pass, not read from what the batch started
        # with. A sweep over hundreds of games outlives the conditions it
        # began in — a game launched halfway through, memory filling up —
        # and `self._backup_max_inflight or ...` pinned the ceiling to the
        # machine as it looked at the first job. The helper caches its own
        # inputs, so this costs a dict lookup most of the time.
        cap = backup_max_inflight()
        self._backup_max_inflight = cap
        while True:
            with self._backup_lock:
                if len(self._backup_inflight) >= cap:
                    return
                if not self._backup_job_queue:
                    return
                job = self._backup_job_queue.popleft()
                gid = job["game_id"]
                self._backup_queued.discard(gid)
                if gid in self._backup_inflight:
                    continue
                self._backup_inflight.add(gid)
            self._run_backup_job(job)

    def _run_backup_job(self, job: dict):
        """Create a backup for a game in a background thread to avoid UI freeze.

        Always uses entry.save_paths — the user's own confirmed paths — and
        nothing else. Deliberately NOT aware of live-tracking's own
        not-yet-confirmed PATH detections: this is the general-purpose
        backup helper used by broad operations too (e.g. "backup all",
        which iterates every game's save_paths), and those must never see
        _backup_provisional_paths' own separate mechanism (the in-game
        timer, a save-changed event, only for as long as this game has NO
        confirmed path at all — normal and that kind of provisional backup
        are never mixed).

        It IS aware of one other kind of "not confirmed yet", though: the
        game's own IDENTITY (see _identity_still_ambiguous) — which
        library entry a name-similarity match landed on can still be
        wrong, so a backup taken before that question is answered is
        filed pre_confirmation too, resolved the same way (promoted, or
        moved onto the entry the mystery actually resolves to) once it is.
        """
        game_id = job["game_id"]
        force_full = job.get("force", False)
        silent = job.get("silent", False)
        entry = get_library().get_by_id(game_id)
        if not entry:
            # No library game under this id. It may still be an ARCHIVE — a
            # save folder handed over without adding the game — which has
            # its own folders to re-read. Dropping the job here is how "back
            # up everything" came to mean "everything in the library".
            self._run_archive_backup_job(job)
            return
        if self._backup_batch and job.get("batch"):
            done = len(self._backup_batch.get("completed_ids") or [])
            total = int(self._backup_batch.get("total") or 0)
            self._backup_batch_notice.update_progress(done, total, entry.name)
        config = get_config()
        max_mb = config.get("max_backup_size_mb", 512)
        name = entry.name
        save_paths = list(entry.save_paths or [])
        exe_path = entry.exe_path
        computed = entry.computed_folder_name
        excluded = entry.excluded_save_paths
        # Still a mystery which entry this really is: file it temporary,
        # same as an unconfirmed auto-add — see _identity_still_ambiguous.
        # Read BEFORE the identity banner (_check_auto_scan_for_game, right
        # after this same exit backup) has any chance to resolve it.
        identity_alts = self._identity_still_ambiguous(game_id)
        # The job's own check_unbacked intent (set only by manual "Backup
        # Now" / Backup Tutti call sites) still doesn't apply while THIS
        # game is actually being tracked right now — a manual click mid-
        # session is not "outside the game" just because the button that
        # started it also exists when nothing is running.
        check_unbacked = bool(job.get("check_unbacked")) and not any(
            g.id == game_id for g in get_monitor().currently_playing())
        # An unresolved regression/unbacked warning is the OTHER existing
        # reason a backup stays temporary (create_backup's pre_confirmation)
        # — only for the two automatic call sites that opt in (notif_gated:
        # the reactive backup_during_game path, the exit backup). Written
        # temporary rather than skipped outright: the session is never left
        # completely unprotected while the warning sits unanswered, but
        # nothing written during that window is trusted as real history —
        # excluded from cloud upload, never auto-promoted (see the action
        # handlers in _on_overlay_action, which promote/discard explicitly
        # on the player's own choice). Still subject to the same local
        # rotation/retention limits as any other backup.
        notif_pending = (bool(job.get("notif_gated"))
                         and self._launch_notification_pending(game_id))
        # A provisional entry with no note at all, or the same note a
        # normal trusted backup gets, is indistinguishable from real
        # history in every list that shows it (the Backups page, the
        # restore picker) — both already render whatever note is here, so
        # giving each pre_confirmation reason its own is the whole fix.
        # Identity takes priority when (rarely) both apply at once: it's
        # the older, more fundamental mystery — which game this even is.
        config_changed = bool(job.get("config_changed"))
        exit_backup = bool(job.get("exit_backup"))
        _note = (t('main.auto_pending_identity') if identity_alts
                else t('main.auto_pending_review') if notif_pending
                else t('main.auto_config_change') if config_changed
                else "")

        def _do_backup():
            mgr = get_backup_manager()
            backup, created, regressed_to = None, False, None
            try:
                backup, created, regressed_to = mgr.create_backup(
                    game_id, name, save_paths,
                    exe_path=exe_path,
                    note=_note,
                    max_size_mb=max_mb,
                    force=force_full,
                    computed_folder_name=computed,
                    excluded_paths=excluded,
                    pre_confirmation=bool(identity_alts) or notif_pending,
                    identity_alternates=identity_alts,
                    report_regression=True,
                    check_unbacked=check_unbacked,
                    config_changed=config_changed,
                    bypass_debounce=exit_backup,
                )
            except Exception:
                # Still reported, as "nothing was backed up": the result is
                # what ends the job (_on_backup_done -> _finish_backup_job).
                # Without it the game stays in _backup_inflight, every later
                # backup of it is dropped as a duplicate and the exit backup
                # is parked in _exit_backup_rerun for good.
                logger.exception("Backup failed for %s", game_id)
            # Its own tag, independent of identity_alts — a game can be
            # BOTH an identity mystery and mid regression/unbacked warning
            # at once, and promote/discard_pre_confirmation_backups need
            # to tell the two apart. See mark_notif_gated.
            if backup and notif_pending:
                try:
                    mgr.mark_notif_gated(backup.backup_id)
                except Exception:
                    logger.exception("Could not tag the temporary backup of %s", game_id)
            with self._backup_lock:
                self._backup_results.append(
                    (game_id, backup, silent, created, job.get("batch", False),
                     regressed_to, check_unbacked))
            from PySide6.QtCore import QMetaObject, Qt
            try:
                QMetaObject.invokeMethod(
                    self, "_on_backup_done",
                    Qt.ConnectionType.QueuedConnection,
                )
            except RuntimeError:
                logger.debug("Backup: MainWindow destroyed before result delivery")

        threading.Thread(target=_do_backup, daemon=True).start()

    def _run_archive_backup_job(self, job: dict):
        """Re-read an archive's folders, off the GUI thread like any backup."""
        game_id = job["game_id"]
        mgr = get_backup_manager()
        if not mgr.has_local_entries(game_id):
            # Nothing on this machine to re-read — an archive listed off the
            # provider is the usual case. The job still has to END the way
            # every other one does: "back up, then sync" is what the Backups
            # page asks for under a provider filter, and returning here left
            # that request stranded in the pending set, to fire unasked after
            # some later, unrelated backup of the same archive.
            if not job.get("batch"):
                self._sync_after_backup_if_asked(game_id)
            self._finish_backup_job(game_id, batch=job.get("batch", False))
            return
        if self._backup_batch and job.get("batch"):
            done = len(self._backup_batch.get("completed_ids") or [])
            total = int(self._backup_batch.get("total") or 0)
            self._backup_batch_notice.update_progress(
                done, total, self._batch_item_name(game_id))

        # An archive has no game session to be "inside" or "outside" of, so
        # this job's own check_unbacked/force intent (set only by the
        # single-archive-backup button and Backup Tutti) applies directly —
        # no "currently playing" carve-out needed the way a library game's
        # job gets. See rebackup_archive's own docstring.
        _force = bool(job.get("force"))
        _check_unbacked = bool(job.get("check_unbacked"))

        def _do_archive():
            created = False
            regressed_to = None
            try:
                created, detail, regressed_to = mgr.rebackup_archive(
                    game_id, force=_force, check_unbacked=_check_unbacked,
                    report_regression=True)
                if not created:
                    # "unchanged" and "source unavailable" are both ordinary
                    # outcomes for an archive, not failures of the batch —
                    # so is a regression hold-back, reported separately below
                    # rather than through this log line.
                    logger.info("Archive %s not rewritten: %s", game_id, detail)
            except Exception:
                logger.exception("Archive backup failed for %s", game_id)
            with self._backup_lock:
                self._backup_results.append(
                    (game_id, None, job.get("silent", True), created,
                     job.get("batch", False), regressed_to, _check_unbacked))
            from PySide6.QtCore import QMetaObject, Qt
            try:
                QMetaObject.invokeMethod(
                    self, "_on_backup_done",
                    Qt.ConnectionType.QueuedConnection,
                )
            except RuntimeError:
                logger.debug("Backup: MainWindow destroyed before result delivery")

        threading.Thread(target=_do_archive, daemon=True).start()

    def _backup_game(self, game_id: str, force_full: bool = False, silent: bool = False,
                     check_unbacked: bool = False, notif_gated: bool = False,
                     config_changed: bool = False, exit_backup: bool = False):
        """Enqueue a single-game backup under the adaptive concurrency cap."""
        from core.concurrency import backup_max_inflight
        self._backup_max_inflight = backup_max_inflight()
        self._enqueue_backup(game_id, force_full=force_full, silent=silent,
                             part_of_batch=False, check_unbacked=check_unbacked,
                             notif_gated=notif_gated, config_changed=config_changed,
                             exit_backup=exit_backup)
        self._pump_backup_queue()

    def _on_game_details_changed(self, game_id: str, what: str = "") -> None:
        """An edit changed something a backup does not carry (see AddGameDialog.details_changed).

        "name": the game was renamed. Nothing writes a backup for that, so it was only marked
        "pending" and left there until a backup, a sweep or the ⟳ happened to send it. It is
        sent now - the rule is the one for every other automatic send, "sync after backup" -
        for a game that is in the cloud already; one that never was is not uploaded for the
        first time just because its title changed.

        "details": developer, year, tags, languages and the rest describe the game in the
        library, and reach the provider only inside the exported configuration, on a timer
        of days. When that export is switched on it is brought forward (see
        _export_config_soon)."""
        parts = {p.strip() for p in (what or "").split(",")}
        if "name" in parts:
            entry = get_library().get_by_id(game_id)
            if entry is not None:
                if entry.sync_status == "synced":
                    try:
                        get_library().update_game_fields(game_id, sync_status="pending")
                    except Exception:
                        logger.debug("Could not mark the renamed game as pending sync", exc_info=True)
                    entry = get_library().get_by_id(game_id) or entry
                if (entry.sync_status == "pending" and entry.save_paths
                        and get_config().get("auto_sync_after_backup", True)):
                    logger.info(f"Auto-syncing {entry.name} after it was renamed")
                    self._sync_game(game_id)
        if "merged" in parts:
            self._sync_after_merge(game_id)
        if "details" in parts:
            self._export_config_soon()

    def _sync_after_merge(self, game_id: str) -> None:
        """Cards that had been in the cloud were merged into this one: send it now, whatever "sync
        after backup" says - the person asked for the merge, and the provider still holds the other
        card's copy under its own folder. The sync is what copies it under this card's folder and,
        once that is confirmed, removes the old one (see core.merge_cards). Offline, or with a sync
        already running for the game, the card is left "pending" (the merge itself sets it) and the next sync
        does the same."""
        entry = get_library().get_by_id(game_id)
        if entry is None:
            return
        if not get_orchestrator().is_online():
            logger.info(f"{entry.name} was merged; it is synced when a provider is connected")
            return
        logger.info(f"Syncing {entry.name} after cards were merged into it")
        self._sync_game(game_id)

    def _on_folders_config_changed(self, key: str, _value=None) -> None:
        if key in ("library_folders", "library_folders_deleted"):
            self._export_config_soon()

    # The wait before an edit's configuration export, so that several edits in a row make one.
    _EXPORT_SOON_MS = 20_000

    def _export_config_soon(self) -> None:
        """The library or the settings changed: push the configuration once things have been quiet for a
        moment. Only when the person switched the export on; whether anything that matters changed is
        decided by the push itself (core.config_sync.is_push_due)."""
        if not get_config().get("auto_export_config_enabled", True):
            return
        timer = getattr(self, "_export_soon_timer", None)
        if timer is None:
            timer = self._export_soon_timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(self._maybe_run_auto_export_config)
        timer.start(self._EXPORT_SOON_MS)

    def on_game_config_changed(self, game_id: str, what: str = "") -> None:
        """What a game's backups are MADE OF has just changed — its save paths,
        the ones unticked, the files unticked inside them, which install it
        points at. Back the new configuration up now, and let the provider know.

        A rename already does the second half (BackupManager.apply_game_rename);
        nothing did either for these, so until the next backup trigger the
        history described a configuration that no longer existed — and the next
        launch measured the saves against it and called the difference
        "unbacked". The backup written here carries the new configuration, is
        indexed (which marks the game unpublished for the provider) and, when
        "sync after backup" is on, goes up like any other (see _on_backup_done).

        Skipped while the paths are still to be confirmed: that backup would be
        a trusted one, uploaded, of folders nobody has approved yet — the
        provisional pipeline and the confirmation panel own that case.
        """
        entry = get_library().get_by_id(game_id)
        if entry is None or not entry.save_paths:
            return
        if entry.requires_confirmation and not entry.save_paths_confirmed:
            logger.info(f"Config change for {entry.name} ({what}): paths await "
                        f"confirmation — no backup yet")
            return
        logger.info(f"Config change for {entry.name} ({what}): backing up the new configuration")
        if entry.sync_status == "synced":
            try:
                get_library().update_game_fields(game_id, sync_status="pending")
            except Exception:
                logger.debug("Could not mark the game as pending sync", exc_info=True)
        # notif_gated: while a launch regression / unbacked warning is still
        # unanswered this is written as a temporary copy, like every other
        # automatic trigger — a settings edit does not answer the warning.
        self._backup_game(game_id, silent=True, config_changed=True,
                          notif_gated=True)

    def _finish_backup_job(self, game_id: str, batch: bool = False,
                           created: bool = False):
        from core import pending_batch_jobs as _pbj
        with self._backup_lock:
            self._backup_inflight.discard(game_id)
            rerun_exit = game_id in self._exit_backup_rerun
            self._exit_backup_rerun.discard(game_id)
        if rerun_exit:
            # An exit backup was asked for while another backup of this game
            # was still running — see _enqueue_backup. Whatever kind of job
            # that was, including one of a sweep: the flag is already
            # cleared, so skipping it here would lose the exit backup.
            QTimer.singleShot(0, lambda gid=game_id: self._backup_game(
                gid, force_full=False, notif_gated=True, exit_backup=True))
        if batch and self._backup_batch:
            pending = [g for g in (self._backup_batch.get("pending_ids") or [])
                       if g != game_id]
            completed = list(self._backup_batch.get("completed_ids") or [])
            if game_id and game_id not in completed:
                completed.append(game_id)
            self._backup_batch["pending_ids"] = pending
            self._backup_batch["completed_ids"] = completed
            # Count only genuinely NEW backups. The completion message must
            # say how many backups were actually created — not how many
            # games were checked (dedup skips inflate that number).
            if created and game_id and game_id not in self._backup_batch["created_ids"]:
                self._backup_batch["created_ids"].append(game_id)
            total = int(self._backup_batch.get("total") or 0)
            done = len(completed)
            name = self._batch_item_name(pending[0]) if pending else ""
            self._backup_batch_notice.update_progress(done, total, name)
            persist = (not pending) or (done % 8 == 0)
            _pbj.mark_game_done(_pbj.KEY_BACKUP_ALL, game_id, persist=persist)
            if not pending:
                try:
                    _pbj.flush()
                except Exception:
                    pass
                created_ids = list(self._backup_batch.get("created_ids") or [])
                then_sync = bool(self._backup_batch.get("then_sync"))
                self._backup_batch = None
                try:
                    get_library().end_bulk()
                except Exception:
                    logger.debug("end_bulk after Backup Tutti failed", exc_info=True)
                done_msg = self._backup_batch_done_message(created_ids)
                self._backup_batch_notice.finish(done_msg)
                # One aggregated toast at the end (the queue is already built;
                # a plain append, no per-game rebuilds). Respect the same
                # setting that gates single-backup toasts. A single created
                # backup reports the game's name, not just the number.
                try:
                    if (get_config().get("show_overlay_on_backup", True)
                            and self._overlay):
                        _bname = ""
                        if len(created_ids) == 1:
                            _bname = self._batch_item_name(created_ids[0])
                        self._overlay.show_batch_done(
                            "backup", len(created_ids), _bname)
                except Exception:
                    logger.debug("batch toast after Backup Tutti failed", exc_info=True)
                self._update_sidebar_status()
                try:
                    self._overview_page.refresh()
                except Exception:
                    pass
                try:
                    self._backups_page._load_games()
                    self._backups_page._refresh_list()
                except Exception:
                    pass
                # Deferred a turn (like the sync half below): fires after
                # this function's own final _pump_backup_queue() call, so a
                # modal review never stalls other jobs still queued behind
                # the concurrency cap.
                QTimer.singleShot(0, self._maybe_show_regression_review)
                from ui.helpers import trim_process_memory
                QTimer.singleShot(400, trim_process_memory)
                # The backups are on disk; now publish them. "Sync after
                # backup" is a rule about backups, and a sweep is backups —
                # so it applies here too, once, at the end. What a sweep must
                # never do is sync PER GAME as it goes: twenty-one syncs
                # racing twenty-one backups is what the per-item guard below
                # exists to stop, and it is a different thing from this.
                #
                # Deferred a turn so the completion notice for the backup
                # half is on screen before the sync half takes it over.
                if then_sync or get_config().get("auto_sync_after_backup", True):
                    QTimer.singleShot(0, self._sync_all_after_backup)
        if not batch:
            with self._backup_lock:
                no_more_backups = not self._backup_inflight and not self._backup_job_queue
            if no_more_backups:
                # Deferred a turn: fires after the _pump_backup_queue() call
                # below, so a modal review never stalls other jobs still
                # queued behind the concurrency cap.
                QTimer.singleShot(0, self._maybe_show_regression_review)
                if not self._is_game_running():
                    self._release_idle_documents(force_all=True)
                    from ui.helpers import trim_process_memory
                    QTimer.singleShot(400, lambda: trim_process_memory(full=True))
        self._pump_backup_queue()

    def _maybe_show_regression_review(self):
        """End of a backup run (single or Backup Tutti): put up the review
        panel for anything create_backup held back — same treatment either
        way, per game_id so a game appearing in both never double-queues.
        """
        if not self._backup_regression_review:
            return
        items = []
        for game_id, (game_name, flag) in self._backup_regression_review.items():
            kind = "unbacked" if flag == "unbacked" else "regression"
            older = None if kind == "unbacked" else flag
            items.append((game_id, game_name, kind, older))
        self._backup_regression_review = {}
        from ui.dialogs.regression_review_dialog import RegressionReviewDialog
        dlg = RegressionReviewDialog(items, parent=self)
        dlg.exec()
        # Restores answered in the panel start now that its modal has unwound,
        # one after another (each can raise dialogs of its own).
        for i, (gid, backup_id) in enumerate(dlg.pending_restores):
            # safety_provisional=True: what this overwrites is itself the
            # unverified state the panel exists to review — its own pre-restore
            # safety copy stays a side copy, not real history (see
            # restore_backup's docstring).
            QTimer.singleShot(
                200 * i, lambda g=gid, b=backup_id: self._restore_game_by_id(
                    g, b, confirmed=True, safety_provisional=True))

    def _settle_held_back(self, game_id: str, keep: bool) -> None:
        """A held-back regression/unbacked backup has been ANSWERED — by the
        review panel or by the overlay's own buttons: whatever was waiting on
        the answer stops waiting.

        The pending warning is dropped (it otherwise keeps the game's in-game
        timer, reactive backup and exit backup switched off, and keeps the
        hotkey re-summoning a question already answered), and the temporary
        captures made while it sat unanswered get their verdict: kept states
        become real history, rejected ones are discarded.
        """
        self._pending_regression.pop(game_id, None)
        if self._pending_cloud_notification.get(game_id) in ("regression", "unbacked"):
            self._pending_cloud_notification.pop(game_id, None)
        try:
            mgr = get_backup_manager()
            if keep:
                mgr.promote_pre_confirmation_backups(
                    game_id, note=t('main.auto_confirmed'), include_notif_gated=True)
            else:
                mgr.discard_pre_confirmation_backups(
                    game_id, include_notif_gated=True)
        except Exception:
            logger.debug(f"Could not settle held-back backups for {game_id}",
                         exc_info=True)

    def _sync_all_after_backup(self):
        """Second half of "sync everything": the backups are current now."""
        try:
            self._overview_page._launch_sync_all()
        except Exception:
            logger.exception("Sync Tutti could not start after its backups")

    def _backup_batch_done_message(self, created_ids: list) -> str:
        """Completion notice for Backup Tutti.

        The progress bar counts every game CHECKED (21/21), but the completion
        message must only count the backups that were actually CREATED — the
        rest were dedup-skipped (content unchanged). One game → show its name;
        more than one → just the number; zero → nothing new to say.
        """
        n = len(created_ids)
        if n == 0:
            return t("batch.backup_done_none")
        if n == 1:
            name = self._batch_item_name(created_ids[0])
            return (t("batch.backup_done_one", name=name) if name
                    else t("batch.backup_done", done=1))
        return t("batch.backup_done", done=n)

    def _batch_item_name(self, game_id: str) -> str:
        """What to call one item of a batch, library game or archive.

        The batch reaches both, so every place that names one has to. Asking
        the library alone left an archive nameless — in the progress line,
        and in a completion notice that then fell back to counting instead
        of saying which one it was.
        """
        if not game_id:
            return ""
        entry = get_library().get_by_id(game_id)
        if entry is not None:
            return entry.name
        return get_backup_manager().archive_display_name(game_id)

    def _backup_provisional_paths(self, game_id: str, silent: bool = True):
        """Back up whatever live tracking has found so far for a game that
        has NO confirmed save path yet — a TEMPORARY/provisional backup the
        user can restore in-game even before ever confirming anything.

        Standalone from the normal backup pipeline (_backup_game) by
        design: normal and provisional backups must never mix. Runs
        exclusively while entry.save_paths is completely empty — the
        moment the user confirms even a single path, it moves into
        entry.save_paths and this mechanism stops touching this game
        entirely (see auto_scan_dialog.py's confirm handler and
        BackupManager.resolve_pre_confirmation_backups). Any OTHER path
        live tracking finds after that point is still discovered and
        surfaced through _pending_auto_scans for the user to review later,
        but is deliberately not auto-backed-up — it isn't the user's
        confirmed path yet, and provisional mode has already ended for
        this game.
        """
        entry = get_library().get_by_id(game_id)
        if not entry or entry.save_paths:
            return   # nothing to do, or already confirmed — not this mechanism's job
        if not entry.auto_backup_enabled:
            return
        if get_config().get("scan_auto_accept_games", {}).get(entry.id):
            return   # user suppressed confirmation for this game — avoid churn
        pre_scanned = getattr(self, '_pending_auto_scans', {}).get(entry.id, [])
        if not pre_scanned:
            return
        config = get_config()
        max_mb = config.get("max_backup_size_mb", 512)
        _note = t('main.auto_pre_confirm')
        _name = entry.name

        import threading
        def _do_backup():
            backup, created = get_backup_manager().create_backup(
                game_id, _name, pre_scanned,
                exe_path=entry.exe_path,
                note=_note,
                max_size_mb=max_mb,
                force=False,
                computed_folder_name=entry.computed_folder_name,
                excluded_paths=entry.excluded_save_paths,
                pre_confirmation=True,
                return_status=True,
                extra_metadata={get_backup_manager().TIMER_BACKUP_KEY: True},
            )
            if created:
                from PySide6.QtCore import QMetaObject, Qt
                try:
                    QMetaObject.invokeMethod(
                        self, "_show_ingame_provisional_backup_notif",
                        Qt.ConnectionType.QueuedConnection,
                    )
                except RuntimeError:
                    logger.debug("Backup: MainWindow destroyed before notification")

        threading.Thread(target=_do_backup, daemon=True).start()

    def _review_unsynced_details(self, game_id: str):
        """The card's "values not in sync": the other PC has different values for this game (core.config_sync). The
        web search's chip window opens with them - each field on "Keep current" until another value is picked - and
        what is picked is written to the game. What is kept is not asked about again until the other PC changes it."""
        from core import config_sync
        from PySide6.QtWidgets import QDialog
        from ui.dialogs.search_enrichment import EnrichmentMergeDialog
        lib = get_library()
        entry = lib.get_by_id(game_id)
        pending = config_sync.pending_details(entry)
        machine = pending.pop("", "") or "?"
        if entry is None or not pending:
            self._library_page.refresh_game_status(game_id)
            return
        current = {"name": entry.name, "has_image": True}
        model = {"name": [], "images": [], "tags": [], "languages": [], "reviews": [], "source_meta": {},
                 "base_key": "remote", "base_result": None}
        for field, chip_field in config_sync.DETAIL_FIELDS.items():
            current[chip_field] = str(getattr(entry, field, "") or "")
            model[chip_field] = ([{"source": "remote", "sources": ["remote"], "value": pending[field]}]
                                 if field in pending else [])
        model["current"] = current
        dlg = EnrichmentMergeDialog(model, lambda _key: machine, self, show_back=False,
                                    intro=t("config_sync.details_intro", machine=machine))
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return          # (nothing written; the card keeps saying so)
        sel = dlg.selection()
        taken, kept = {}, []
        for field, chip_field in config_sync.DETAIL_FIELDS.items():
            if field not in pending:
                continue
            value = sel.get(chip_field)
            if value:
                taken[field] = value
            else:
                kept.append(field)
        config_sync.resolve_details(game_id, kept)
        if taken:
            lib.update_game_fields(game_id, **taken)     # (refreshes the card, and goes up with the next push)
        self._library_page.refresh_game_status(game_id)

    def _show_provisional_paths_manager(self, game_id: str):
        """Let the user review and confirm a game's provisional (live-tracking-
        discovered, not-yet-confirmed) saves from the library — the SAME
        confirmation dialog used at game-exit (AutoScanDialog), just
        reachable any time instead of only right after playing.

        Confirming there adds the kept paths to entry.save_paths (ending
        provisional mode for this game) and resolves every pre-confirmation
        backup per path — promoted for what was kept, discarded for what
        was rejected (see AutoScanDialog's confirm handler and
        BackupManager.resolve_pre_confirmation_backups). If a kept path
        has no backup at all yet (e.g. discovery outran the debounce
        timer), a normal backup is created for it immediately so
        confirming never leaves a path with nothing to restore from.

        Candidate paths are the union of this session's _pending_auto_scans
        (if the game was played this session) and whatever paths existing
        provisional backups already cover (so this still works after an
        app restart, when _pending_auto_scans has reset to empty but the
        backups themselves are still on disk).
        """
        entry = get_library().get_by_id(game_id)
        if not entry:
            return
        paths = set(getattr(self, '_pending_auto_scans', {}).get(game_id, []))
        for b in get_backup_manager().get_backups_for_game(game_id):
            if (b.cloud_metadata or {}).get("pre_confirmation"):
                paths.update(b.save_paths or [])

        # An identity mystery on its own justifies opening the panel even
        # with nothing new in the path list — this session's own live
        # alternates when still around, else whatever the identity-pending
        # backups themselves recorded (restart-safe — see
        # BackupManager.identity_pending_info).
        identity_alternates = self._identity_still_ambiguous(game_id)
        identity_exe = entry.exe_path if identity_alternates else ""
        if not identity_alternates:
            identity_exe, identity_alternates = get_backup_manager().identity_pending_info(game_id)

        if not paths and not identity_alternates:
            return   # nothing provisional left to review (already resolved elsewhere)
        from ui.dialogs.auto_scan_dialog import show_auto_scan_dialog
        dlg = show_auto_scan_dialog(self, pre_scanned_paths=sorted(paths) if paths else None,
                                    game_id=game_id, user_initiated=True,
                                    auto_scan=bool(paths),
                                    identity_new_exe_path=identity_exe,
                                    identity_alternates=identity_alternates)
        if dlg and identity_alternates:
            self._wire_identity_choice(dlg)
        if not dlg:
            # Every candidate turned out non-selectable (e.g. already
            # excluded) once filtered — still open the panel so the click
            # visibly does something, just empty rather than auto-scanning.
            dlg = show_auto_scan_dialog(self, None, game_id=game_id,
                                        user_initiated=True, auto_scan=False,
                                        identity_new_exe_path=identity_exe,
                                        identity_alternates=identity_alternates)
            if dlg and identity_alternates:
                self._wire_identity_choice(dlg)
        if dlg:
            # Whatever the user does in the panel — confirm (kept paths move to
            # save_paths) or discard everything (provisional backups deleted) —
            # the card badge must re-render. Confirm rides game_updated, but a
            # pure discard changes no entry field, so refresh on close covers
            # the reverse transition (Provvisorio → no saves).
            dlg.finished.connect(
                lambda *_: self._library_page.refresh_game_status(game_id))

    @Slot()
    def _on_backup_done(self):
        """Handle backup completion on the GUI thread."""
        batch = False
        regressed_to = None
        check_unbacked = False
        with self._backup_lock:
            if not self._backup_results:
                return
            try:
                item = self._backup_results.popleft()
                if len(item) == 7:
                    (game_id, backup, silent, created, batch, regressed_to,
                     check_unbacked) = item
                elif len(item) == 6:
                    game_id, backup, silent, created, batch, regressed_to = item
                elif len(item) == 5:
                    game_id, backup, silent, created, batch = item
                else:
                    game_id, backup, silent, created = item
            except IndexError:
                return
        try:
            entry = get_library().get_by_id(game_id)
            if entry is None:
                # An ARCHIVE: no library row, so everything below — the
                # notice AND the sync that follows a backup — was skipped,
                # which is why backing one up by hand said nothing and sent
                # nothing anywhere. Its own ending, same two rules.
                if regressed_to is not None and check_unbacked:
                    # Same review panel a library game's held-back backup
                    # gets (see the branch below) — an archive has no
                    # card badge or launch-time check to ever catch this
                    # otherwise, so the outside-game review panel is the
                    # ONLY place this ever surfaces for one. See
                    # rebackup_archive's own check_unbacked/report_regression.
                    name = get_backup_manager().archive_display_name(game_id) or game_id
                    self._backup_regression_review[game_id] = (name, regressed_to)
                self._archive_backup_finished(
                    game_id, created=bool(created), silent=silent, batch=batch,
                    held_back=(regressed_to is not None))
                return
            if regressed_to is not None:
                # Held back by create_backup's regression/unbacked gate —
                # NOT a normal dedup skip (that's backup truthy + created
                # False + regressed_to None, handled below). Nothing was
                # written, so there is nothing to announce or sync. The
                # watcher's own pending-files bookkeeping still needs
                # clearing, or this same held-back state re-triggers the
                # backup flow on every tick while it waits.
                try:
                    from core.watcher import mark_game_files_backed_up
                    mark_game_files_backed_up(game_id)
                except Exception:
                    pass
                # Only a user-initiated "outside the game" job (manual
                # Backup Now, Backup Tutti — check_unbacked was True for it)
                # ever puts this in front of the player. The exit backup and
                # the in-game timer can land here too for the regression
                # half of the gate (that hold-back is unconditional), but
                # popping a modal over a game that just launched or is still
                # running elsewhere would be exactly the kind of surprise
                # the launch-time notifications go through a priority queue
                # to avoid — this path has no such queue, so it stays silent
                # for them instead (logged in create_backup already).
                if check_unbacked:
                    self._backup_regression_review[game_id] = (entry.name, regressed_to)
            elif backup:

                # `created` (from create_backup's return_status) says precisely
                # whether this was a genuinely new backup or a dedup-skip that
                # returned the existing latest entry — no timestamp guessing, so a
                # backup made seconds after the previous one is no longer
                # misclassified as new (the spurious "unchanged but synced" bug).
                from datetime import datetime

                # Always mark pending watcher files as backed up — whether the
                # backup is genuinely new or a dedup skip (content unchanged).
                # Without this, dedup-skipped files stay pending forever and
                # re-trigger the backup flow on every filesystem event.
                try:
                    from core.watcher import mark_game_files_backed_up
                    mark_game_files_backed_up(game_id)
                except Exception:
                    pass

                if created:
                    # Use atomic field update to avoid clobbering concurrent
                    # playtime changes from the monitor's exit handler.
                    from datetime import timezone as _tz
                    lib = get_library()
                    lib.update_game_fields(
                        game_id,
                        last_backed_up=datetime.now(_tz.utc).isoformat(),
                        machine_id=get_machine_id(),
                    )

                    # Any pre_confirmation backup (identity-ambiguous OR
                    # notif_gated's temporary one — see _run_backup_job):
                    # "created" but not trusted, so it must not go up to
                    # the cloud either — sync/base.py already excludes it
                    # from what a sync uploads, but skipping the sync CALL
                    # itself here avoids a network round trip for something
                    # that has nothing new to actually publish.
                    _bmeta = (backup.cloud_metadata or {}) if backup else {}
                    _is_provisional = bool(_bmeta.get("pre_confirmation"))
                    # Narrower, for the toast only: specifically the
                    # notif_gated reason. The pre-existing identity-
                    # ambiguous case keeps its normal "created" toast,
                    # unchanged — only a still-pending regression/unbacked
                    # warning makes announcing "backed up" a contradiction.
                    _notif_provisional = _is_provisional and not _bmeta.get("identity_pending")

                    config = get_config()
                    # Not per game inside a sweep: twenty-one syncs racing
                    # twenty-one backups freezes the UI the way toast spam
                    # did. The sweep syncs ONCE when it finishes — see
                    # _finish_backup_job — so the setting is still honoured.
                    if (not batch and not _is_provisional
                            and config.get("auto_sync_after_backup", True)
                            and entry.save_paths):
                        # Not while THIS game is still the one playing: the
                        # periodic in-game backup timer (see
                        # _start_ingame_backup_timer) keeps a local safety
                        # net running throughout a session, but syncing on
                        # every one of those ticks means real network
                        # activity firing mid-session, unasked, every
                        # backup_interval_sec — not what "sync after backup"
                        # is for. Left as sync_status="pending" (untouched
                        # here), so the exit backup's own pass through this
                        # same branch — by then no longer "currently
                        # playing" — picks it up normally; if that exit
                        # backup dedup-skips because nothing changed since
                        # the last in-game tick, the existing "reconcile
                        # pending sync status" path on a dedup-skip already
                        # catches it too. A manual/idle backup (this game
                        # not playing at all) is never held back.
                        still_playing = any(
                            g.id == game_id for g in get_monitor().currently_playing())
                        orch = get_orchestrator()
                        if still_playing:
                            logger.debug(
                                f"Auto-sync deferred for {entry.name}: "
                                f"still playing, will sync at exit")
                        elif orch.is_online():
                            logger.info(f"Auto-syncing after backup for {entry.name}")
                            orch.sync_game(
                                entry.id, entry.name, entry.save_paths,
                                exe_path=entry.exe_path,
                                computed_folder_name=entry.computed_folder_name,
                                name_history=list(entry.name_history))

                    if silent or batch or _notif_provisional:
                        # A notif_gated provisional write stays quiet even
                        # when the caller (e.g. the exit backup) didn't ask
                        # for silent=True — telling the player "backed up"
                        # in the same breath the overlay is still warning
                        # that this content isn't trusted would contradict
                        # it.
                        logger.info(
                            f"{'Temporary' if _notif_provisional else 'Auto'}-backup "
                            f"created silently for {entry.name}")
                    elif config.get("show_overlay_on_backup", True):
                        self._status_bar.showMessage(
                            t("notifications.backup_created", game=entry.name), 5000)
                        if self._overlay:
                            self._overlay.show_backup_done(entry.name)
                    else:
                        logger.info(
                            f"Backup created for {entry.name} (notifications disabled)")
                else:
                    # Dedup skip — content unchanged since the previous backup.
                    # That previous backup can itself be the temporary one
                    # notif_gated filed (a later tick landing on the same,
                    # still-unresolved, still-unverified content) — the same
                    # "don't publish it" rule applies here as in the
                    # created branch above.
                    _bmeta = (backup.cloud_metadata or {}) if backup else {}
                    _is_provisional = bool(_bmeta.get("pre_confirmation"))
                    # Narrower, for the toast only — see the created branch.
                    _notif_provisional = _is_provisional and not _bmeta.get("identity_pending")
                    config = get_config()
                    # Also an index the provider has not been told about (a
                    # rename, an edited note): the saves are unchanged, which
                    # is why this branch was reached, and that must not mean
                    # "nothing to publish".
                    try:
                        _index_behind = get_backup_manager().game_needs_publish(game_id)
                    except Exception:
                        _index_behind = False
                    _needs_reconcile = (
                        entry.sync_status == "pending"
                        or getattr(entry, "pending_local_wins", False)
                        or _index_behind
                    )
                    if (not batch and not _is_provisional
                            and _needs_reconcile
                            and config.get("auto_sync_after_backup", True)
                            and entry.save_paths):
                        orch = get_orchestrator()
                        if orch.is_online():
                            logger.info(
                                f"Reconciling pending sync status for {entry.name} "
                                f"(backup unchanged)")
                            orch.sync_game(
                                entry.id, entry.name, entry.save_paths,
                                exe_path=entry.exe_path,
                                computed_folder_name=entry.computed_folder_name,
                                name_history=list(entry.name_history))
                    if not silent and not batch and not _notif_provisional:
                        # Same reasoning as the created branch above: quiet
                        # for a notif_gated provisional dedup-skip too, not
                        # just a provisional create — either way it's
                        # reassurance about content the same session's own
                        # overlay is still calling unverified. The pre-
                        # existing identity-ambiguous case keeps its normal
                        # toast, unchanged.
                        msg = t("notifications.backup_unchanged", game=entry.name)
                        self._status_bar.showMessage(msg, 4000)
                        if self._overlay:
                            self._overlay.show_backup_done(entry.name, skipped=True)
        finally:
            # Asked for explicitly, so it runs whether or not the backup
            # wrote anything and whether or not the setting is on: the
            # caller wanted this one published, and an unchanged backup is
            # still the thing to publish.
            if not batch:
                self._sync_after_backup_if_asked(game_id)
            self._finish_backup_job(game_id, batch=batch, created=bool(created))

    def _archive_backup_finished(self, game_id: str, created: bool,
                                 silent: bool, batch: bool,
                                 held_back: bool = False):
        """The end of a backup of an archive: say so, then send it up.

        The same two rules a library game gets — announce unless silenced,
        and sync afterwards when that setting is on — applied to the one
        kind of backup that had neither.

        held_back: create_backup's regression/unbacked gate held this one
        back rather than nothing genuinely being different (see
        _on_backup_done's ARCHIVE branch) — "unchanged" would be actively
        wrong to say here, not just unhelpful: the review panel the caller
        already queued this into is about to open, saying so right
        underneath it would flatly contradict it. Same reasoning as
        _notif_provisional on the library-game side.
        """
        mgr = get_backup_manager()
        name = mgr.archive_display_name(game_id)
        if not name:
            return                     # not an archive either: nothing to say
        config = get_config()
        if not silent and not batch:
            if created and config.get("show_overlay_on_backup", True):
                self._status_bar.showMessage(
                    t("notifications.backup_created", game=name), 5000)
                if self._overlay:
                    self._overlay.show_backup_done(name)
            elif not created and not held_back:
                self._status_bar.showMessage(
                    t("notifications.backup_unchanged", game=name), 4000)
                if self._overlay:
                    self._overlay.show_backup_done(name, skipped=True)
        # Not per item inside a sweep, for the same reason the library path
        # is not: the sweep syncs once at the end instead.
        if created and not batch and config.get("auto_sync_after_backup", True):
            logger.info("Auto-syncing after the backup of archive %s", name)
            self._sync_archive(game_id)

    def _restore_game_latest(self, game_id: str):
        """Open backup picker — RestoreDialog handles its own confirmation."""
        from ui.dialogs.restore_dialog import RestoreDialog
        dlg = RestoreDialog(game_id, parent=self)
        # confirmed=True because RestoreDialog already asked the user
        dlg.restore_confirmed.connect(
            lambda bid: self._restore_game_by_id(game_id, bid, confirmed=True)
        )
        dlg.exec()

    def _ask_which_archive_root(self, roots: list):
        """Which of an archive's folders to restore.

        ``None`` for all of them, ``False`` when the user walked away, and
        otherwise the chosen record. A popup rather than a dialog because
        this is the same question the library's save-folder dropdown asks —
        short label, full path on hover — and it is asked from a button.
        """
        from PySide6.QtWidgets import QMenu
        from PySide6.QtGui import QCursor
        menu = QMenu(self)
        menu.setToolTipsVisible(True)
        header = menu.addAction(t("backup.restore_which_path"))
        header.setEnabled(False)
        menu.addSeparator()
        act_all = menu.addAction(t("backup.restore_all_paths"))
        menu.addSeparator()
        by_action = {}
        for rec in roots:
            src = rec.get("source") or ""
            if src:
                parts = Path(src).parts
                label = str(Path(*parts[-2:])) if len(parts) >= 2 else src
            else:
                label = rec.get("root") or "?"
            action = menu.addAction(f"📂  {label}")
            # The full source path, and whether it is here — restoring into
            # a folder that is gone is a different decision from restoring
            # into one that is not.
            tip = src or rec.get("root") or ""
            if src and not rec.get("exists"):
                tip = f"{tip}  —  {t('backup.restore_source_missing')}"
            action.setToolTip(tip)
            by_action[action] = rec
        chosen = menu.exec(QCursor.pos())
        if chosen is None:
            return False
        if chosen is act_all:
            return None
        return by_action.get(chosen)

    def _restore_game_by_id(self, game_id: str, backup_id: str, confirmed: bool = False,
                            safety_provisional: bool = False):
        """Restore backup_id for game_id.  If confirmed=False, ask the user first.
        For orphan backups (no game in library), prompts user with custom file picker.

        safety_provisional: forwarded to restore_backup — True only from the
        regression review panel, where what's being overwritten is itself
        an unverified/regressed state (see restore_backup's own docstring).
        False (the default) for every ordinary restore this also serves —
        the Backups page, RestoreDialog, the quick-restore hotkey."""
        lib_entry = get_library().get_by_id(game_id)
        bk = get_backup_manager().get_backup(backup_id)
        target_dir = ""
        is_orphan = lib_entry is None or not bk or not bk.save_paths

        only_roots = None
        if is_orphan:
            # Archive with no library game: ask where to put it. Library
            # restores are untouched — they still resolve their own absolute
            # or relative save paths as always.
            from ui.widgets.file_pickers import pick_folder
            # An archive holds one folder per source, and ONE chosen
            # destination answers for one of them. With more than one, ask
            # which — the same question the library's save-folder dropdown
            # asks, in the same shape.
            roots = get_backup_manager().archive_roots(bk) if bk else []
            picked = None
            if len(roots) > 1:
                picked = self._ask_which_archive_root(roots)
                if picked is False:
                    return
                if picked is not None:
                    only_roots = {picked["root"]}
            # Open ON the folder the archive was made from, when that folder
            # is still there. Restoring an archive almost always means putting
            # it back where it came from, and without this the picker started
            # at the drive root and the user re-navigated every single time.
            # Follow the CHOSEN folder when there was a choice: opening on
            # some other source would be an invitation to put it in the
            # wrong place.
            start_dir = ""
            for _r in ([picked] if picked else roots):
                if _r.get("exists"):
                    start_dir = _r["source"]
                    break
            if not start_dir and bk is not None and picked is None:
                for _src in get_backup_manager().orphan_source_paths(bk):
                    if _src and Path(_src).is_dir():
                        start_dir = _src
                        break
            # save_target: this folder is where the archive is about to be
            # UNPACKED, so the confirm button says "Save", not "Select".
            target_dir = pick_folder(
                self, t("backup.select_restore_destination"), start_dir,
                save_target=True)
            if not target_dir:
                return

        if not confirmed and not is_orphan:
            if bk:
                from core import to_local_dt
                _dt = to_local_dt(bk.created_at)
                if _dt is not None:
                    from i18n import format_dt
                    dt = format_dt(_dt, "%d %b %Y %H:%M")
                else:
                    dt = bk.created_at[:16] if bk.created_at else "?"
                reply = question_window_modal(
                    self, t("backup.restore_confirm_title"),
                    t("backup.restore_confirm_body", date=dt),
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                )
                if reply != QMessageBox.StandardButton.Yes:
                    return

        # Run restore in a background thread so the UI stays responsive
        # during zip decompression.  The result is delivered to the GUI
        # thread via _on_restore_step1_done which handles the retry flow.
        self._status_bar.showMessage(t("backup.restoring"), 0)
        import threading

        def _do_restore():
            mgr = get_backup_manager()
            # The library game this restore is FOR, not just the id the backup
            # happens to be filed under: a copy that came from another PC keeps
            # that PC's id, and without this the game's install folder (where
            # its chain says the files belong) could not be found.
            result = mgr.restore_backup(
                backup_id, target_dir=target_dir, only_roots=only_roots,
                lib_game_id=game_id if lib_entry is not None else "",
                safety_provisional=safety_provisional)
            # Remember what WE put there: landing on that exact state is
            # the intended outcome, and must not read as a regression. Both
            # the in-memory dict (this session) and the persisted flag on
            # the backup entry itself (survives an app restart) are kept.
            self._last_restored[game_id] = backup_id
            mgr.mark_last_restored(game_id, backup_id)
            with self._restore_lock:
                self._restore_results.append(("step1", game_id, backup_id, result, target_dir))
            from PySide6.QtCore import QMetaObject, Qt
            try:
                QMetaObject.invokeMethod(
                    self, "_on_restore_step1_done",
                    Qt.ConnectionType.QueuedConnection,
                )
            except RuntimeError:
                pass

        threading.Thread(target=_do_restore, daemon=True).start()

    @Slot()
    def _on_restore_step1_done(self):
        """Handle initial restore result on the GUI thread."""
        with self._restore_lock:
            # Find the step1 result
            pending = None
            for i, item in enumerate(self._restore_results):
                if isinstance(item, tuple) and len(item) == 5 and item[0] == "step1":
                    pending = item
                    del self._restore_results[i]
                    break
        if pending is None:
            return
        _, game_id, backup_id, result, target_dir = pending
        self._status_bar.clearMessage()

        if result.success:
            if target_dir:
                self._status_bar.showMessage(
                    t("backup.restore_orphan_success", path=target_dir), 4000)
            elif result.used_fallback_dir:
                # Files were written, but NOT to the game's real save
                # location — every save_path was still a foreign-user path
                # after resolution (see restore_backup's hard safety gate).
                # A silent "success" here would be indistinguishable from a
                # real restore, so this needs its own, unambiguous message
                # rather than folding into _finalize_restore's normal
                # success path.
                warning_window_modal(
                    self, t("backup.restore_confirm_title"),
                    t("backup.restore_fallback_warning", path=result.used_fallback_dir),
                )
            self._finalize_restore(game_id)
            return

        if not result.failed:
            self._status_bar.showMessage(t("backup.restore_failed"), 4000)
            return

        # Some files failed — offer to freeze the game process
        n_failed = len(result.failed)
        failed_names = ", ".join(Path(f).name for f in result.failed[:3])
        if n_failed > 3:
            failed_names += f" (+{n_failed - 3})"

        reply = question_window_modal(
            self, t("backup.restore_confirm_title"),
            t("backup.restore_locked_files",
              count=n_failed, files=failed_names),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            if result.restored:
                self._finalize_restore(game_id)
            return

        # Find game PID and retry with freeze in background
        freeze_pid = self._find_game_pid(game_id)
        if not freeze_pid:
            warning_window_modal(
                self, t("backup.restore_confirm_title"),
                t("backup.restore_cant_find_process"),
            )
            if result.restored:
                self._finalize_restore(game_id)
            return

        self._status_bar.showMessage(t("backup.restoring"), 0)
        _first_result = result
        import threading

        def _do_retry():
            retry = get_backup_manager().restore_backup(
                backup_id,
                freeze_pid=freeze_pid,
                only_files=set(_first_result.failed),
            )
            with self._restore_lock:
                self._restore_results.append(("step2", game_id, _first_result, retry))
            from PySide6.QtCore import QMetaObject, Qt
            try:
                QMetaObject.invokeMethod(
                    self, "_on_restore_step2_done",
                    Qt.ConnectionType.QueuedConnection,
                )
            except RuntimeError:
                pass

        threading.Thread(target=_do_retry, daemon=True).start()

    @Slot()
    def _on_restore_step2_done(self):
        """Handle freeze-retry restore result on the GUI thread."""
        with self._restore_lock:
            pending = None
            for i, item in enumerate(self._restore_results):
                if isinstance(item, tuple) and len(item) == 4 and item[0] == "step2":
                    pending = item
                    del self._restore_results[i]
                    break
        if pending is None:
            return
        _, game_id, first_result, retry = pending
        self._status_bar.clearMessage()

        if retry.success:
            self._finalize_restore(game_id)
            return

        # Freeze didn't help — inform user
        if retry.failed:
            detail = "\n".join(retry.errors[:5])
            warning_window_modal(
                self, t("backup.restore_confirm_title"),
                t("backup.restore_still_failed",
                  count=len(retry.failed)) + "\n\n" + detail,
            )
        if first_result.restored or retry.restored:
            self._finalize_restore(game_id)

    def _finalize_restore(self, game_id: str):
        """Update library after a successful (or partial) restore, and — this
        was the missing half — actually tell the user it worked.

        Previously this method only updated internal bookkeeping
        (mark_backed_up / sync_status) with no status-bar message, no
        overlay, nothing. The restore itself was completing correctly on
        disk, but from the user's side clicking "Restore" appeared to do
        nothing at all, since there was no confirmation of any kind on the
        success path (contrast with backup creation, which always shows a
        status-bar message and an overlay toast — see the auto-backup tick
        handler above). show_restore_result() already existed on the
        overlay and was already wired up for the *quick-restore* flow — it
        just was never connected here, on the main Backups/Library page
        restore path.
        """
        entry = get_library().get_by_id(game_id)
        if entry:
            entry.mark_backed_up(get_machine_id())
            if get_orchestrator().is_online():
                entry.sync_status = "pending"
            get_library().update_game(entry)

        game_name = entry.name if entry else ""
        self._status_bar.showMessage(
            t("backup.restore_success", game=game_name) if game_name
            else t("backup.restore_success_generic"),
            5000,
        )
        if self._overlay and get_config().get("show_overlay_on_backup", True):
            self._overlay.show_restore_result(True, game_name)

        # A launcher's automatic sync reacts on its own schedule: some
        # overwrite within a second of seeing the files change, others only
        # when their client next talks to the server. One sample would catch
        # the fast ones and miss the rest, so the state is looked at a few
        # times over the first minute. The check stops at the first hit, and
        # the next game launch remains the backstop for anything slower.
        for delay in self._REGRESSION_AFTER_RESTORE_MS:
            QTimer.singleShot(
                delay,
                lambda gid=game_id: self._check_save_regression(gid, after_restore=True))

    _REGRESSION_AFTER_RESTORE_MS = (3000, 10000, 30000, 60000)

    def _find_game_pid(self, game_id: str) -> int:
        """Find the PID of a running game using the monitor's public API.
        Handles launcher→child process scenarios (e.g., launcher.exe spawns game.exe)."""
        entry = get_library().get_by_id(game_id)
        if not entry or not entry.exe_path:
            return 0
        try:
            return get_monitor().find_game_process(game_id, entry.exe_path)
        except Exception as e:
            logger.warning(f"Could not find game PID: {e}")
        return 0

    def _confirm_launch_target(self, entry, target: str) -> bool:
        """True when Play may start *target* for *entry*: nothing about it to
        ask, already answered yes on this PC, or answered yes now.

        A card's launch target is data, and a card can arrive from an imported
        file, another PC or a friend. A plain program or a known launcher's
        link starts as always; a script, a shortcut, a program on a network
        share or an unknown kind of link is shown to the player first, once
        (see core.launch_trust)."""
        from core.launch_trust import approve, needs_asking, shown
        concern = needs_asking(entry.id, target)
        if not concern:
            return True
        reply = question_window_modal(
            self, t("launch_trust.title"),
            t("launch_trust.text", name=entry.name, target=shown(target),
              kind=t(f"launch_trust.kind_{concern}")),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
            {QMessageBox.StandardButton.Yes: t("launch_trust.start")},
        )
        if reply != QMessageBox.StandardButton.Yes:
            logger.info(f"Launch of {entry.name} cancelled at the question about {target!r} ({concern})")  # i18n-ignore (log text)
            return False
        approve(entry.id, target)
        logger.info(f"Launch target of {entry.name} approved on this PC: {target!r} ({concern})")  # i18n-ignore (log text)
        return True

    def _launch_game(self, game_id: str):
        """Launch the game - via launcher URL if available, otherwise directly.
        
        When launching via URL, if game exists by exe_path, update appid."""
        entry = get_library().get_by_id(game_id)
        if not entry or (not entry.exe_path and not entry.appid):
            self._status_bar.showMessage(t("status.no_executable"), 3000)
            return
        
        # Both launches go through core.resolvers, which owns the
        # platform split: this used to hand every non-Windows machine
        # "xdg-open" — a Linux command macOS does not have, so launching by
        # launcher URL simply failed there — and to exec the exe path
        # directly, which cannot work for a macOS .app (a directory).
        from core.resolvers import NoWindowsRunnerError, launch_executable, launch_with_url
        launched_via_url = False
        if entry.appid:
            # A link of a kind no game launcher uses is asked about first
            # (core.launch_trust) - asked, never refused. No means nothing
            # starts: the executable is not tried behind the player's back.
            if not self._confirm_launch_target(entry, entry.appid):
                return
            if launch_with_url(entry.appid):
                launched_via_url = True
                self._status_bar.showMessage(t('core.launching_via_launcher', name=entry.name), 3000)
            else:
                logger.warning(f"Launch via URL failed for {entry.name}: {entry.appid}")
                if not entry.exe_path:
                    # Nothing else to start (the launcher is missing): said
                    # plainly, not as the shell's error for an empty path.
                    self._status_bar.showMessage(f"{t('core.launch_failed')}: {entry.name}", 5000)
                    return

        if not launched_via_url:
            # Same for a script, a shortcut or a program on a share.
            if not self._confirm_launch_target(entry, entry.exe_path):
                return
            try:
                note = launch_executable(entry.exe_path)
                if note == "fetching_proton":
                    # umu has no Proton to use yet and downloads one: minutes in which nothing shows on screen unless the player is told.
                    self._status_bar.showMessage(t("core.launch_fetching_proton", name=entry.name), 20000)
                else:
                    self._status_bar.showMessage(f"{t('core.launching')} {entry.name}…", 3000)
            except NoWindowsRunnerError as e:
                # Not a failure to start but nothing to start it WITH: said clearly, on screen until it is read - a status-bar line is gone in 5 s.
                logger.warning(f"Launch failed for {entry.exe_path}: {e}")
                self._status_bar.showMessage(f"{t('core.launch_failed')}: {entry.name}", 5000)
                warning_window_modal(
                    self, t("core.launch_no_runner_title"),
                    t("core.launch_no_runner_macos" if e.platform == "macos" else "core.launch_no_runner_linux", name=entry.name))
                return
            except Exception as e:
                self._status_bar.showMessage(f"{t('core.launch_failed')}: {e}", 5000)
                logger.warning(f"Launch failed for {entry.exe_path}: {e}")
                return

        # We know a game is starting — the monitor should not have to
        # rediscover that on an idle-rate timer. After a quiet spell its
        # interval has backed off to four times the base, so the process was
        # not even looked for until seconds after the user pressed Play, and
        # only then did the runtime threshold start counting.
        try:
            get_monitor().nudge()
        except Exception:
            logger.debug("could not nudge the process monitor", exc_info=True)

    def _on_folder_appeared(self, game_id: str):
        """Save folder just appeared for the first time.
        If user hasn't yet confirmed save paths for this game, suggest scanning now."""
        entry = get_library().get_by_id(game_id)
        if not entry:
            return
        if entry.save_paths_confirmed:
            # User already confirmed paths — silently update watcher paths
            self._watcher.watch_game(game_id, entry.save_paths, game_name=entry.name)
            return
        # Show persistent status bar invite
        self._status_bar.showMessage(
            t('main.save_folder_detected', name=entry.name), 8000
        )
        # Also flash overlay if visible
        if self._overlay:
            from core.engines.game_engine import engine_display, engine_for_game
            self._overlay.show_game_launched(
                entry.name, entry.exe_path or "",
                engine=engine_display(engine_for_game(entry)))

    def _remove_game(self, game_id: str):
        entry = get_library().get_by_id(game_id)
        if not entry:
            return
        exe_path = entry.exe_path

        # Ask for confirmation before removing. A game with backups stays in the archive - the Library's "Not
        # installed" view - unless the box is ticked: then its backups on this computer go too, and nothing of it
        # is left to list there (it also keeps an archive from standing beside the same game added again).
        # Unticked by default: removing from the library never deleted saves, and still does not by itself.
        from core.backup import get_backup_manager
        bm = get_backup_manager()
        archive_folders = bm.archive_folders_for_game(game_id)
        also_archive = False
        if archive_folders:
            count = sum(bm.archive_backup_count(f) for f in archive_folders)
            reply, also_archive = question_with_checkbox_window_modal(
                self, t("app.name"),
                t("library.remove_confirm", name=entry.name),
                t("library.remove_from_archive_too", count=count),
                checked=False,
            )
        else:
            reply = question_window_modal(
                self, t("app.name"),
                t("library.remove_confirm", name=entry.name),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            )
        if reply != QMessageBox.StandardButton.Yes:
            return

        # The archive first: the removal below keeps the game's card beside whatever backups are left.
        if also_archive:
            for folder in archive_folders:
                bm.delete_archive(folder)

        # Remove from library
        get_library().remove_game(game_id)

        # Clean up tracking for this exe
        if exe_path:
            self._session_shown_exes.discard(exe_path)
            self._overlay_shown_exes.discard(exe_path)

        # Clean up icon cache subfolder for this game - unless the game stays in the archive: its Not installed
        # card shows the same cover.
        from core.constants import get_install_folder_name
        if entry.name:
            if also_archive or not archive_folders:
                self._delete_game_icon_dir(get_install_folder_name(
                    entry.exe_path or "", entry.name, entry.id, entry.computed_folder_name))
            self._exit_dialog_shown_exes.discard(exe_path)
            self._pending_unknown.pop(exe_path, None)
            
            # Allow overlay to show again for this exe in future
            monitor = get_monitor()
            if hasattr(monitor, 'clear_seen_exe'):
                monitor.clear_seen_exe(exe_path)

    def _edit_game(self, game_id: str):
        # Same game already shelved → reopen that card; otherwise a new edit.
        if self.resurrect_shelved_add_for_entry(game_id) is not None:
            return
        entry = get_library().get_by_id(game_id)
        if entry:
            from PySide6.QtCore import QTimer
            QTimer.singleShot(0, lambda e=entry: self._open_edit_game_dialog(e))

    def _open_edit_game_dialog(self, entry):
        dlg = AddGameDialog(entry=entry, parent=self)
        self._wire_add_game_shelve(dlg)
        dlg.show_and_build()

    def _edit_archived_game(self, game_id: str):
        """A Not installed card clicked: its card beside its saves opens in Add/Edit (web search included), and
        Save rewrites that card - the game stays where it is (core.archive_games)."""
        archived = self._library_page.archived_game(game_id)
        if archived is None:
            return
        if self.resurrect_shelved_add_for_entry(game_id, archived=True) is not None:
            return
        from PySide6.QtCore import QTimer
        QTimer.singleShot(0, lambda a=archived: self._open_archived_card_dialog(a))

    def _open_archived_card_dialog(self, archived):
        import copy as _copy
        dlg = AddGameDialog(entry=_copy.deepcopy(archived.entry), parent=self, archived=archived)
        dlg.archived_saved.connect(lambda _gid: self._library_page.refresh_archived())
        self._wire_add_game_shelve(dlg)
        dlg.show_and_build()

    def _add_archived_game(self, game_id: str):
        """"Add to library" on a Not installed card: the game goes back under its own id - the id its backups are
        filed under, so they are its backups again at once - with the program this machine ran it from. Launched,
        it is asked about its saves as any game with saves in the archive is. A program that is not there any
        more opens the edit panel, to point it at where the game is now."""
        archived = self._library_page.archived_game(game_id)
        lib = get_library()
        if archived is None or lib.get_by_id(game_id) is not None:
            return
        from core import archive_games
        entry = lib.add_game(archive_games.entry_to_restore(archived))
        if not entry.save_paths:
            entry = self._link_archive_save_paths(entry)
        archive_games.store_entry(entry)            # this machine has it again
        logger.info(f"Not installed game added back to the library: {entry.name}")
        self._status_bar.showMessage(t("library.archived_added", name=entry.name), 4000)
        # (the view stays where it is: the library's game_added redraws it - Not installed loses the title, All games
        # and the player's folders show it as an installed card)
        exe = entry.exe_path or ""
        if not entry.appid and not (exe and Path(exe).exists()):
            from PySide6.QtCore import QTimer
            QTimer.singleShot(0, lambda e=entry: self._open_edit_game_dialog(e))

    @staticmethod
    def _delete_game_icon_dir(game_folder: str) -> None:
        from core.constants import USER_DATA_DIR
        if not game_folder:
            return
        game_icon_dir = USER_DATA_DIR / "icons" / game_folder
        if game_icon_dir.exists():
            try:
                import shutil
                shutil.rmtree(game_icon_dir)
            except Exception:
                pass

    def _delete_archived_game(self, game_id: str):
        """"Delete" on a Not installed card: its backups on this computer, its card and its pictures go, and it
        is gone from the view. The provider's copies are left alone, as every local delete leaves them."""
        archived = self._library_page.archived_game(game_id)
        if archived is None:
            return
        from core.backup import get_backup_manager
        bm = get_backup_manager()
        name = archived.entry.name
        reply = question_window_modal(
            self, t("app.name"),
            t("library.delete_archived_confirm", name=name, count=bm.archive_backup_count(archived.folder)),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            default_button=QMessageBox.StandardButton.Cancel,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        bm.delete_archive(archived.folder)
        from core.constants import get_install_folder_name
        e = archived.entry
        self._delete_game_icon_dir(get_install_folder_name(e.exe_path or "", e.name, e.id, e.computed_folder_name))
        self._status_bar.showMessage(t("library.archived_deleted", name=name), 4000)
        self._library_page.refresh_archived()

    def _link_archive_save_paths(self, entry):
        """A game put back from the archive with no save paths of its own (its card predates them, or it never
        had one): the newest backup says where its saves go, and that becomes the game's - linked, nothing
        restored. The same reading _apply_orphan_backup_to_game(restore=False) makes of an orphan archive: a
        recorded chain gives the destination on this machine; without one, the place the backup was taken from
        counts only where it is really there. What cannot be placed keeps its chain for later; the launch then
        asks about the saves as for any game whose saves are only in the archive."""
        try:
            from core.backup import get_backup_manager
            from core.registry_saves import is_registry_path
            bm = get_backup_manager()
            rows = bm.get_backups_for_game(entry.id)
            if not rows:
                return entry
            newest = bm.newest_archive_row(rows) or max(rows, key=lambda b: b.created_dt)
            from core.zip_guard import save_root_refused
            _row_is_local = (getattr(newest, "origin", "local") or "local") == "local"
            paths: list[str] = []
            for p, chain, dest, from_origin in self._row_destinations(entry, newest):
                if is_registry_path(p) and not _row_is_local:
                    continue    # (a registry key a friend's or another PC's backup names is never made the game's own)
                if from_origin:
                    dest = p if (is_registry_path(p) or Path(p).exists()) else ""
                if dest and not is_registry_path(dest) and save_root_refused(dest):
                    continue    # (not a place saves can go: core.zip_guard.save_root_refused)
                if not dest:
                    if chain and not (entry.save_chain or "").strip():
                        entry.save_chain = chain
                    continue
                if dest not in paths:
                    paths.append(dest)
                    if chain:
                        entry.record_path_chain(dest, chain)
            if paths or (entry.save_chain or "").strip():
                entry.save_paths = paths
                entry.save_paths_confirmed = bool(paths)
                get_library().update_game(entry)
            logger.info(f"{entry.name!r} back from the archive: {len(paths)} save path(s) linked from its newest backup")
        except Exception:
            logger.exception(f"Could not link the archived save paths of {entry.name!r}")
        return entry

    def _sync_game(self, game_id: str):
        entry = get_library().get_by_id(game_id)
        if not entry:
            # An ARCHIVE — a save folder handed over without adding the game,
            # so it is in no library listing. Returning here is why the only
            # way to get one into the cloud was to wait for a sweep.
            self._sync_archive(game_id)
            return
        orch = get_orchestrator()
        if not orch.is_online():
            self._status_bar.showMessage(t("sync.no_provider"), 4000)
            return
        orch.sync_game(game_id, entry.name, entry.save_paths, exe_path=entry.exe_path, computed_folder_name=entry.computed_folder_name, name_history=list(entry.name_history))
        self._status_bar.showMessage(t("sync.syncing"), 2000)

    def _backup_then_sync(self, game_id: str):
        """Back this one up, then send it up. In that order.

        What the Backups page asks for when the listing on screen is the
        provider's: the point there is to publish, but publishing whatever
        backup happens to exist would send yesterday's saves and call it
        done. Same rule as "sync everything", one item wide.
        """
        if not game_id:
            return
        if not hasattr(self, "_sync_after_backup_ids"):
            self._sync_after_backup_ids = set()
        self._sync_after_backup_ids.add(game_id)
        self._backup_game(game_id)

    def _sync_after_backup_if_asked(self, game_id: str) -> bool:
        """True when this id was queued as "back up, then sync"."""
        ids = getattr(self, "_sync_after_backup_ids", None)
        if not ids or game_id not in ids:
            return False
        ids.discard(game_id)
        self._sync_game(game_id)
        return True

    def _sync_archive(self, game_id: str):
        """Send one archive up, the way a library game's ⟳ does."""
        job = get_backup_manager().orphan_sync_job(game_id)
        if not job:
            return
        orch = get_orchestrator()
        if not orch.is_online():
            self._status_bar.showMessage(t("sync.no_provider"), 4000)
            return
        orch.sync_game(job["game_id"], job["game_name"], job["save_paths"],
                       exe_path="",
                       computed_folder_name=job["computed_folder_name"],
                       name_history=[])
        self._status_bar.showMessage(t("sync.syncing"), 2000)

    # ── i18n ──────────────────────────────────────────────────────────────────

    def _connect_i18n(self):
        get_engine().language_changed.connect(self._on_language_changed)

    def _on_language_changed(self, locale: str):
        # Relabeling every page (and rebuilding library chrome) blocks the
        # GUI thread long enough to look hung — same "please wait" sheet as
        # a theme swap.
        from ui.widgets.busy_overlay import busy_over
        # Relabel blocks the GUI thread with no mid-work ticks — show at once.
        with busy_over(self, delay_ms=0) as overlay:
            self._on_language_changed_inner(locale, overlay=overlay)

    def _on_language_changed_inner(self, locale: str, overlay=None):
        if overlay is not None:
            overlay.set_base_text(t("common.please_wait"))
        self.setWindowTitle(t("app.name"))
        # Pins are top-level windows of their own: nothing else in the tree
        # walk below reaches them.
        try:
            from ui.widgets.pins import get_pin_manager
            get_pin_manager().update_locale()
        except Exception as e:
            logger.debug(f"Pin locale refresh failed: {e}")
        # Sidebar
        self._sidebar_logo.setText(t("app.name").upper())
        self._sidebar_tagline.setText(t("app.tagline"))
        self._credits_btn.setText(t("credits.title"))
        self._p2p_friends_btn.setToolTip(t("p2p.friends_button_tooltip"))
        panel = getattr(self, "_p2p_friends_panel", None)
        if panel is not None:
            panel.update_locale()
        # Sidebar status ("Online"/"Offline"/"🎮 <game>") is otherwise only
        # repainted on the next provider/monitor event, so it would stay in
        # the previous language until then — refresh it here explicitly.
        self._update_sidebar_status()
        if overlay is not None:
            overlay.pump()
        # Nav buttons
        for i, (key, icon) in enumerate(self._nav_defs):
            self._nav_buttons[i].update_label(t(key))
        # Not in _nav_defs — it sits under Credits, not with the others.
        self._cheats_nav_btn.update_label(t('cheats.nav'))
        self._sync_add_dlg_nav_tip()
        if self._cheats_page is not None and hasattr(self._cheats_page, 'update_locale'):
            self._cheats_page.update_locale()
        if overlay is not None:
            overlay.pump()
        # Tray menu — rebuild with translated strings
        if hasattr(self, '_tray') and self._tray:
            self._tray.setToolTip(t("app.name"))
            menu = self._tray.contextMenu()
            if menu:
                actions = menu.actions()
                # Account for separators in the action list:
                # Open, separator, Overview, Library, Backups, separator, Quit
                tray_labels = [
                    t("tray.open"), None, t("tray.overview"), t("tray.library"),
                    t("tray.backups"), None, t("tray.quit"),
                ]
                for action, label in zip(actions, tray_labels):
                    if label is not None:
                        action.setText(label)
        # Status bar
        self._status_bar.showMessage(t("status.ready"), 1000)
        # All pages (cheats may still be a lazy placeholder)
        pages = [self._overview_page, self._library_page,
                 self._sync_page, self._backups_page, self._settings_page]
        if self._cheats_page is not None:
            pages.append(self._cheats_page)
        for page in pages:
            if hasattr(page, "update_locale"):
                page.update_locale()
            if overlay is not None:
                overlay.pump()
        name = t(f"languages.{locale}")
        self._status_bar.showMessage(f"🌐 {name}", 3000)

    # ── Cleanup ───────────────────────────────────────────────────────────────

    def _setup_cleanup(self):
        QApplication.instance().aboutToQuit.connect(self._on_quit)

    def _on_quit(self):
        # Never leave the pointer raised on the way out: the counter belongs
        # to this process, and quitting with it up outlives the panel it was
        # raised for.
        try:
            from ui.helpers import SystemCursor
            SystemCursor.release_all()
        except Exception as e:
            logger.debug(f"Cursor restore on quit failed: {e}")
        # Take the pins down without forgetting them — they come back on the
        # next start, which is the point of pinning something.
        try:
            from ui.widgets.pins import get_pin_manager
            get_pin_manager().shutdown()
        except Exception as e:
            logger.debug(f"Pin shutdown failed: {e}")
        # The receive session owns a libtorrent session and its DHT watch:
        # close them rather than leave it to interpreter teardown. Files
        # received but not yet moved are remembered on disk, not lost here.
        svc = getattr(self, "_p2p_receive_svc", None)
        if svc is not None:
            try:
                svc.shutdown()
            except Exception as e:
                logger.debug(f"P2P receive shutdown failed: {e}")
        friends = getattr(self, "_p2p_friends_svc", None)
        if friends is not None:
            try:
                friends.stop()
                friends.store.flush()
            except Exception as e:
                logger.debug(f"P2P friends shutdown failed: {e}")
        # Tor (private mode) ends with the application - it is told to follow this process
        # anyway - this just does not leave it to chance.
        try:
            from core.p2p import tor as _tor
            _tor.shutdown()
        except Exception as e:
            logger.debug(f"Tor shutdown failed: {e}")
        # Stop all in-game backup timers
        for gid in list(self._ingame_backup_timers):
            self._stop_ingame_backup_timer(gid)
        get_monitor().stop()
        if hasattr(self, "_watcher"):
            self._watcher.stop()
        get_orchestrator().shutdown()
        # Disconnect SyncPage signals to prevent stale callbacks during teardown
        if hasattr(self, '_sync_page') and hasattr(self._sync_page, 'disconnect_signals'):
            self._sync_page.disconnect_signals()

        # Clean up overlay and blur modal to disconnect screen signals
        if hasattr(self, '_overlay') and self._overlay:
            if hasattr(self._overlay, 'cleanup'):
                self._overlay.cleanup()
        if hasattr(self, '_blur_modal') and self._blur_modal:
            if hasattr(self._blur_modal, 'cleanup'):
                self._blur_modal.cleanup()

        get_hotkey_manager().unregister_all()
        # Disconnect focus change handler
        try:
            QApplication.instance().focusObjectChanged.disconnect(self._on_focus_changed)
        except (RuntimeError, AttributeError):
            pass
        get_config().save()
        logger.info("SaveSync shutdown complete")