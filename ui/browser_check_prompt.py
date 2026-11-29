"""
The UI of core.browser_check: the "Verify manually" button shown beside an anti-bot error - a 30-second countdown,
then it goes and the page stays skipped, as before. Pressed, the search runs again approved: the browser opens on
SaveSync's start page, where the user is told what to do (pass the check, sign in if they want, close the window),
and the page is read the moment they close it.
"""
import logging

from PySide6.QtCore import QTimer, Signal
from PySide6.QtWidgets import QApplication, QPushButton

logger = logging.getLogger(__name__)


class ManualCheckButton(QPushButton):
    """ "Verify manually (30)": counts down, then hides itself (*expired*); pressed, it hides and emits
    *requested*."""

    requested = Signal()
    expired = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("primary_btn")
        self._left = 0
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self.clicked.connect(self._pressed)
        self.setVisible(False)

    def start(self) -> None:
        from core.browser_check import COUNTDOWN_S
        self._left = COUNTDOWN_S
        self._label()
        self.setEnabled(True)
        self.setVisible(True)
        self._timer.start(1000)

    def stop(self) -> None:
        self._timer.stop()
        self.setVisible(False)

    def _label(self) -> None:
        from i18n import t
        self.setText(t("browser_check.manual", seconds=self._left))
        self.setToolTip(t("browser_check.privacy_note"))     # (what stays of it, said before the browser opens)

    def _tick(self) -> None:
        self._left -= 1
        if self._left <= 0:
            self.stop()
            self.expired.emit()
        else:
            self._label()

    def _pressed(self) -> None:
        self.stop()
        if not confirm_privacy_note(self.window()):
            self.expired.emit()              # (the user changed their mind: the page stays skipped, as when time is up)
            return
        self.requested.emit()


PRIVACY_NOTE_KEY = "browser_check_privacy_note"      # (config: the note shown - until "Don't show again" is ticked)


def confirm_privacy_note(parent) -> bool:
    """Before the browser opens for a manual check: what stays of it, and where to clear it - asked to go on. Not
    shown once the user ticked "Don't show again" (Settings, the anti-bot check browser section, shows it again).
    True to go on."""
    from PySide6.QtWidgets import QCheckBox, QMessageBox
    from core.config_manager import get_config
    from i18n import t
    from ui.modal_helpers import message_box_window_modal
    config = get_config()
    if not config.get(PRIVACY_NOTE_KEY, True):
        return True
    dont_show = QCheckBox(t("browser_check.privacy_dont_show"))
    Ok, Cancel = QMessageBox.StandardButton.Ok, QMessageBox.StandardButton.Cancel
    reply = message_box_window_modal(parent, QMessageBox.Icon.Information, t("browser_check.privacy_title"),
                                     t("browser_check.privacy_note"), Ok | Cancel, default_button=Ok,
                                     button_texts={Ok: t("browser_check.privacy_go")}, checkbox=dont_show)
    if reply != Ok:
        return False
    if dont_show.isChecked():
        config.set(PRIVACY_NOTE_KEY, False)
    return True


_available = None


def available() -> bool:
    """Whether there is a browser to verify in - the button is offered only then. Looked up once per run (on
    Linux it asks xdg-settings, and the GUI must not wait on that each time)."""
    global _available
    if _available is None:
        try:
            from core.browser_check import find_browser
            _available = bool(find_browser()[1])
        except Exception:
            _available = False
    return _available


def clear_browser_data(parent) -> bool:
    """Settings' "Clear SaveSync's browser data" (core.browser_check.clear_data): asked once, then done - and told how
    it went. True when there is nothing of it left."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QMessageBox
    from i18n import t
    from ui.modal_helpers import information_window_modal, question_window_modal, warning_window_modal
    from core import browser_check
    title = t("browser_check.clear_title")
    Yes, Cancel = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.Cancel
    reply = question_window_modal(parent, title, t("browser_check.clear_ask"), Yes | Cancel,
                                  default_button=Cancel, button_texts={Yes: t("browser_check.clear_do")})
    if reply != Yes:
        return False
    import threading
    from PySide6.QtCore import QEventLoop
    got = {}
    done = threading.Event()

    def work():                              # (off the GUI thread: with Firefox it may start it, out of sight, a while)
        try:
            got["result"] = browser_check.clear_data()
        except Exception:
            logger.warning("Anti-bot check: clearing SaveSync's browser data failed", exc_info=True)
        finally:
            done.set()

    QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
    try:
        threading.Thread(target=work, name="browser-data-clear", daemon=True).start()
        while not done.wait(0.05):
            QApplication.processEvents(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
    finally:
        QApplication.restoreOverrideCursor()
    result = got.get("result", "failed")
    if result == "cleared":
        information_window_modal(parent, title, t("browser_check.clear_done"))
    elif result == "empty":
        information_window_modal(parent, title, t("browser_check.clear_empty"))
    elif result == "partial":
        import os
        from core.browser_check import profile_dir
        folder = os.path.dirname(profile_dir("chromium"))
        information_window_modal(parent, title, t("browser_check.clear_partial", folder=folder))
    elif result == "busy":
        warning_window_modal(parent, title, t("browser_check.clear_busy"))
    else:
        warning_window_modal(parent, title, t("browser_check.clear_failed"))
    return result in ("cleared", "empty")


_installed = False


def install() -> None:
    """Once, after the QApplication exists: no browser of this left running when SaveSync quits."""
    global _installed
    if _installed:
        return
    _installed = True
    from core import browser_check
    app = QApplication.instance()
    if app is not None:
        app.aboutToQuit.connect(browser_check.shutdown)
