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

    def _tick(self) -> None:
        self._left -= 1
        if self._left <= 0:
            self.stop()
            self.expired.emit()
        else:
            self._label()

    def _pressed(self) -> None:
        self.stop()
        self.requested.emit()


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
