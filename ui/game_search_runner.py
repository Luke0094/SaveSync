"""
SaveSync - Batch web search after a folder scan.

Deliberately a controller, not a dialog: the run must survive its own window
being closed, so the user can start a search over fifty titles, put it away,
keep using the app, and reopen it later from the sidebar. The panel
(ui/dialogs/game_search_panel.py) is a view onto this object and holds no
state of its own.

One title at a time on a worker thread — the search is network-bound and
already parallel internally — with the cancel flag checked between titles so
stopping is immediate in practice and never leaves a half-applied entry.
"""
import logging
import threading

from PySide6.QtCore import QObject, QThread, Signal

logger = logging.getLogger(__name__)


class _SearchWorker(QThread):
    one_done = Signal(str, str, bool, str)   # game_id, name, matched, detail
    all_done = Signal()

    def __init__(self, game_ids: list, cancel_event: threading.Event, parent=None, approved: bool = False):
        super().__init__(parent)
        self._game_ids = list(game_ids)
        self._cancel = cancel_event
        # A page behind an anti-bot check: skipped and noted (walled_ids), for the panel to offer "Verify manually"
        # at the end - which runs those titles again approved (core.browser_check): through the browser, the
        # user guided through the first one.
        self._approved = approved
        self.walled_ids: list = []
        self.bc_session = None

    def run(self):
        # Normal priority on purpose — a lowered one starves under a game and
        # freezes the GUI with it; see _SaveLoadWorker.run (ui/pages/cheats_page.py).
        from core.library import get_library
        from core.game_api import search_game_info_multi
        from core.enrichment import apply_game_info
        from pathlib import Path

        lib = get_library()
        lib.begin_bulk()
        from core import browser_check
        _browser_session = browser_check.session(approved=self._approved)
        self.bc_session = _browser_session.__enter__()
        try:
            for game_id in self._game_ids:
                if self._cancel.is_set():
                    logger.info("Batch search cancelled")
                    break
                entry = lib.get_by_id(game_id)
                if entry is None:
                    continue
                name = entry.name
                try:
                    folder = ""
                    if entry.exe_path:
                        try:
                            from core.save_detector import _CONTAINER_DIR_NAMES, is_user_profile_dir
                            parent = Path(entry.exe_path).parent
                            # (a program sitting loose in a user's own folder, or in Downloads / Games…: that folder
                            # is the account's or a container, not a title - the same rule as the dialog's hint)
                            folder = ("" if is_user_profile_dir(parent)
                                      or parent.name.casefold() in _CONTAINER_DIR_NAMES else parent.name)
                        except Exception:
                            folder = ""
                    _walls_before = len(self.bc_session.walls)
                    try:
                        results = search_game_info_multi(
                            name,
                            appid=entry.appid or None,
                            enable_web_fallback=True,
                            exe_path=entry.exe_path or "",
                            folder_name=folder,
                        )
                    finally:
                        if len(self.bc_session.walls) > _walls_before:
                            self.walled_ids.append(game_id)     # (a page skipped behind an anti-bot check)
                except Exception as e:
                    logger.debug(f"Search failed for {name}: {e}")
                    self.one_done.emit(game_id, name, False, str(e)[:80])
                    continue

                if self._cancel.is_set():
                    break
                if not results:
                    self.one_done.emit(game_id, name, False, "")
                    continue

                # "Auto-accept the first valid result": the list is already
                # scored best-first and thresholded by the search layer.
                best = results[0]
                try:
                    changed = apply_game_info(entry, best)
                    if changed:
                        lib.update_game(entry)
                    self.one_done.emit(game_id, name, bool(changed),
                                       best.name if best else "")
                except Exception as e:
                    logger.warning(f"Could not apply search result for {name}: {e}")
                    self.one_done.emit(game_id, name, False, str(e)[:80])
        finally:
            _browser_session.__exit__(None, None, None)     # (the browser window, if one opened, closes here)
            lib.end_bulk()
        self.all_done.emit()


class GameSearchRunner(QObject):
    """Owns a batch search. Survives the panel that shows it."""

    progress = Signal(int, int, str)     # done, total, last title
    finished = Signal(int, int, bool)    # matched, total, cancelled
    log_line = Signal(str, bool)         # message, matched
    started = Signal()                   # a run began (the panel goes back to its running state)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._worker = None
        self._cancel = threading.Event()
        self.total = 0
        self.walled_ids: list = []       # titles of the last run that met a page behind an anti-bot check
        self.done = 0
        self.matched = 0
        self.lines: list = []            # (message, matched) — replayed into a reopened panel
        self.cancelled = False
        self.running = False

    # ── Control ──────────────────────────────────────────────────────────────

    def start(
        self,
        game_ids: list,
        *,
        prior_done: int = 0,
        prior_matched: int = 0,
        prior_total: int | None = None,
        prior_completed_ids: list | None = None,
        approved: bool = False,
    ) -> bool:
        """*approved*: the panel's "Verify manually" - these titles' pages behind an anti-bot check go through the
        browser this time (core.browser_check). Never kept with the job: a run resumed at launch skips them."""
        if self.running or not game_ids:
            return False
        self._cancel = threading.Event()
        prior_done = max(0, int(prior_done))
        prior_matched = max(0, int(prior_matched))
        self.total = max(len(game_ids) + prior_done, int(prior_total or 0))
        self.done = prior_done
        self.matched = prior_matched
        self.lines = []
        self.cancelled = False
        self.running = True
        try:
            from core import pending_batch_jobs as _pbj
            from datetime import datetime, timezone
            _pbj.set_job(_pbj.KEY_SEARCH_BATCH, {
                "pending_ids": list(game_ids),
                "completed_ids": list(prior_completed_ids or []),
                "matched": self.matched,
                "started_at": datetime.now(timezone.utc).isoformat(),
            })
        except Exception:
            logger.debug("Could not persist search-batch start", exc_info=True)
        self.walled_ids = []
        self.approved = approved
        self._worker = _SearchWorker(game_ids, self._cancel, approved=approved)
        self._worker.one_done.connect(self._on_one)
        self._worker.all_done.connect(self._on_all)
        self._worker.start()
        logger.info(
            f"Batch web search started for {len(game_ids)} title(s)"
            + (f" (resuming, {prior_done} already done)" if prior_done else "")
            + (" - pages behind an anti-bot check through the browser" if approved else "")
        )
        self.started.emit()
        return True

    def cancel(self):
        """Ask the run to stop. It ends after the title in flight — no entry
        is ever left half-written."""
        if not self.running:
            return
        self.cancelled = True
        self._cancel.set()
        try:
            from core import browser_check
            if self._worker is not None and self._worker.bc_session is not None:
                browser_check.abort(self._worker.bc_session)    # (a page waiting in the browser stops waiting)
        except Exception:
            pass
        logger.info("Batch web search cancel requested")

    def wait(self, ms: int = 15000) -> bool:
        if self._worker is None:
            return True
        return self._worker.wait(ms)

    @property
    def has_run(self) -> bool:
        """True once a search exists to look at — running or finished."""
        return self.total > 0

    # ── Worker callbacks ─────────────────────────────────────────────────────

    def _on_one(self, _game_id: str, name: str, matched: bool, detail: str):
        self.done += 1
        if matched:
            self.matched += 1
        line = f"{name} → {detail}" if (matched and detail and detail != name) else name
        self.lines.append((line, matched))
        self.progress.emit(self.done, self.total, name)
        self.log_line.emit(line, matched)
        try:
            from core import pending_batch_jobs as _pbj
            job = _pbj.mark_game_done(_pbj.KEY_SEARCH_BATCH, _game_id)
            if job is not None:
                _pbj.update_job(_pbj.KEY_SEARCH_BATCH, matched=self.matched)
        except Exception:
            logger.debug("Could not persist search-batch progress", exc_info=True)

    def _on_all(self):
        self.running = False
        # (the titles whose search met a page behind an anti-bot check - the panel's "Verify manually")
        self.walled_ids = list(getattr(self._worker, "walled_ids", []) or [])
        try:
            from core import pending_batch_jobs as _pbj
            # Crash never reaches here (pending stays on disk). Cancel or a
            # clean finish both clear — cancel is intentional stop.
            _pbj.clear_job(_pbj.KEY_SEARCH_BATCH)
        except Exception:
            logger.debug("Could not clear search-batch job", exc_info=True)
        logger.info(f"Batch web search finished: {self.matched}/{self.total} matched"
                    + (" (cancelled)" if self.cancelled else ""))
        self.finished.emit(self.matched, self.total, self.cancelled)
