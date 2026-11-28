"""
SaveSync - Add/Edit Game Dialog
- Image upload/remove with preview
- Save path list with size info, open folder, content preview
- Duplicate exe detection
- Paths are always saved (selected or not selected = saved to library)
"""
import os
import threading
import logging
from pathlib import Path
from typing import Optional

from PySide6.QtCore import Qt, Signal, QTimer, QEvent, QPoint, QEventLoop
from PySide6.QtGui import QPixmap, QColor, QIcon, QFont, QPalette
from PySide6.QtWidgets import (
    QApplication, QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QLineEdit, QFileDialog, QProgressBar, QFrame,
    QWidget, QScrollArea, QSizePolicy, QMessageBox,
    QSpinBox, QCheckBox, QComboBox, QTextEdit,
)

from i18n import t
from ui.helpers import (ElidedCheckBox, apply_adaptive_dialog_size,
                        display_scale, finalize_adaptive_dialog_size,
                        hook_dialog_geometry_save, load_pixmap_any, lock_min_size,
                        mediate_panel_scroll, mediate_page_scroll,
                        open_in_file_manager, open_web_page, restore_dialog_geometry,
                        save_dialog_geometry, scaled, scaled_for_screen,
                        thumbnail_pixmap, viewer_pixmap)
from ui.modal_helpers import question_window_modal, warning_window_modal
from ui.styles.theme import palette
from core.library import GameEntry, get_library
from core.machine import get_machine_id
from core.constants import get_folder_name_for_save, get_install_folder_name

logger = logging.getLogger(__name__)

from ui.image_cache import (_ICON_CACHE_DIR, migrate_icon_cache,
                            _ensure_cache_compressed, picture_stem, move_picture_into)
from ui.dialogs.picture_batch import PictureBatch, LatePictures
from ui.widgets.search_inputs import _GhostLineEdit, _SuggestPopup
from ui.widgets.path_row import PathRow
from ui.dialogs.detect_worker import DetectWorker


class IgnoredPathsDialog(QDialog):
    """Lets the user review and restore save paths that were permanently
    deleted (trash icon) during a post-game-exit save confirmation
    (ui/dialogs/auto_scan_dialog.py).

    Deletion is deliberately permanent (the scanner is told to never
    propose the path again) so a single accidental click used to have no
    way back. This dialog is that way back: it lists every path currently
    on the per-game deleted-paths list and lets the user restore the ones
    they pick, so the next save-confirmation scan considers them again.

    Simple deselection (checkbox left unchecked, but not deleted) is a
    separate, much softer action — it stays as an ordinary, visible entry
    in the game's own save-path list (GameEntry.excluded_save_paths), still
    re-includable any time, and deliberately does NOT appear here.
    """

    def __init__(self, game_id: str, game_name: str, parent=None,
                 extra_paths: Optional[list] = None,
                 session_only: bool = False):
        """*extra_paths*: session-only deletions not yet persisted (the
        confirmation panel deletes locally until Apply) — so a just-trashed
        path can be recovered immediately. Restored paths (both kinds) are
        exposed to the caller via ``self.restored_paths``.

        *session_only*: list ONLY those, leaving the persisted store out.
        The save-confirmation panel opens the dialog this way — there, the
        subject is the handful of paths just proposed, and entries ignored in
        earlier runs were noise between the user and the one row they wanted
        back. Those stay reachable from Settings → excluded paths.
        """
        super().__init__(parent)
        self.game_id = game_id
        self._extra_paths: list = list(extra_paths or [])
        self._session_only = session_only
        self.restored_paths: list = []
        self.restored_session: list = []   # were proposals, removed just now
        self.restored_saved: list = []     # were save folders, removed before
        self._session_set: set = set(extra_paths or [])
        self.setWindowTitle(t("add_game.ignored_paths_dialog_title"))
        self._checkboxes: list[tuple[QCheckBox, str]] = []  # (cb, path)
        self._build()
        self._panel_size = finalize_adaptive_dialog_size(
            self, min_w=480, min_h=320, scroll=self._scroll, list_content=True)

    def _build(self):
        from core.config_manager import get_config
        layout = QVBoxLayout(self)

        desc = QLabel(t("add_game.ignored_paths_dialog_desc_session"
                        if self._session_only
                        else "add_game.ignored_paths_dialog_desc"))
        desc.setWordWrap(True)
        desc.setObjectName("dialog_desc")
        layout.addWidget(desc)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll = scroll
        inner = QWidget()
        inner.setObjectName("transparent_bg")
        inner_layout = QVBoxLayout(inner)
        inner_layout.setContentsMargins(0, 8, 0, 8)

        # Two sections, not one flat list — the same shape the scan panel
        # uses. Where a path came from decides where restoring puts it back:
        # one removed a moment ago was a PROPOSAL and goes back among the
        # proposals, while one removed in an earlier session was a save
        # folder and goes back to being one. Merged into a single list, the
        # user could not see which was which, and neither could the caller.
        session = [p for p in self._extra_paths if p]
        self._session_set = set(session)
        if self._session_only:
            saved = []
        else:
            config = get_config()
            saved = [p for p in config.get(
                "auto_scan_deleted_paths", {}).get(self.game_id, [])
                if p and p not in self._session_set]

        if not session and not saved:
            empty_lbl = QLabel(t("add_game.session_ignored_none" if self._session_only
                                 else "add_game.ignored_paths_none"))
            empty_lbl.setObjectName("dialog_empty")
            inner_layout.addWidget(empty_lbl)
        else:
            for title, group in (
                ("add_game.ignored_section_session", session),
                ("add_game.ignored_section_saved", saved),
            ):
                if not group:
                    continue
                # A heading only when there is something to head, and only
                # when both kinds can appear — a session-only dialog has
                # nothing to tell apart.
                if not self._session_only and (session and saved):
                    head = QLabel(t(title))
                    head.setObjectName("form_section_lbl")
                    inner_layout.addWidget(head)
                for path in group:
                    inner_layout.addLayout(self._make_row(path))

        inner_layout.addStretch()
        scroll.setWidget(inner)
        layout.addWidget(scroll)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        close_btn = QPushButton(t("add_game.close"))
        close_btn.clicked.connect(self.reject)
        restore_btn = QPushButton(t("add_game.restore_selected_paths"))
        restore_btn.setObjectName("primary_btn")
        restore_btn.clicked.connect(self._restore_selected)
        restore_btn.setEnabled(bool(self._checkboxes))
        btn_row.addWidget(close_btn)
        btn_row.addWidget(restore_btn)
        layout.addLayout(btn_row)

    def _make_row(self, path: str) -> QHBoxLayout:
        row = QHBoxLayout()
        # Elided: the dialog is a fixed-width review list, and a path longer
        # than it would otherwise widen the dialog until the "Deleted" tag
        # fell off the right edge. Full path stays in the tooltip, and the
        # restore logic reads it from self._checkboxes, not from the label.
        cb = ElidedCheckBox()
        cb.setObjectName("list_cb_sm")
        cb.setFullText(path)
        tag = QLabel(t("add_game.ignored_paths_deleted_label"))
        tag.setObjectName("deleted_tag")
        row.addWidget(cb, 1)
        row.addWidget(tag)
        self._checkboxes.append((cb, path))
        return row

    def _restore_selected(self):
        """Remove checked paths from the deleted-paths list so the next
        scan considers them again."""
        to_restore = {p for cb, p in self._checkboxes if cb.isChecked()}

        if not to_restore:
            self.reject()
            return

        from core.config_manager import get_config
        config = get_config()

        # Touch the store only when there IS something stored to un-ignore:
        # a game still being added has no id (and nothing persisted), and
        # session-only restores would otherwise write a junk "" key and
        # trigger a pointless config write + Settings refresh.
        deleted_cfg = dict(config.get("auto_scan_deleted_paths", {}))
        stored = list(deleted_cfg.get(self.game_id, [])) if self.game_id else []
        if stored:
            remaining = [p for p in stored if p not in to_restore]
            if remaining != stored:
                deleted_cfg[self.game_id] = remaining
                config.set("auto_scan_deleted_paths", deleted_cfg)

        # Taking it off the deleted list is only half of putting it back. A
        # binned FILE is recorded twice — once as a deleted path, and once as
        # an exclusion under the save path it lives in — so clearing only the
        # first left it restored in name and still left out of every backup.
        # The entry is matched by rejoining each exclusion to its own path,
        # which is what makes the file return to the path it was binned from
        # rather than to whichever path happens to share its name.
        if self.game_id:
            excl_cfg = dict(config.get("auto_scan_excluded_files", {}))
            game_excl = dict(excl_cfg.get(self.game_id, {}) or {})
            changed = False
            for save_path, rels in list(game_excl.items()):
                kept = [r for r in (rels or [])
                        if str(Path(save_path) / r) not in to_restore]
                if kept != list(rels or []):
                    changed = True
                    if kept:
                        game_excl[save_path] = kept
                    else:
                        game_excl.pop(save_path, None)
            if changed:
                if game_excl:
                    excl_cfg[self.game_id] = game_excl
                else:
                    excl_cfg.pop(self.game_id, None)
                config.set("auto_scan_excluded_files", excl_cfg)
                logger.info(
                    "Restored %d file exclusion(s) for game %s",
                    len(to_restore), self.game_id)

        # Session-only entries aren't in the store — the caller reads this
        # to un-delete them locally and re-propose the rows.
        #
        # Split as well as merged: the caller has to send a restored
        # proposal and a restored save folder to two different places, and
        # only this dialog knows which list a path was drawn from.
        session_set = getattr(self, "_session_set", set())
        self.restored_session = sorted(p for p in to_restore if p in session_set)
        self.restored_saved = sorted(p for p in to_restore
                                     if p not in session_set)
        self.restored_paths = sorted(to_restore)
        logger.info(f"Restored {len(to_restore)} previously deleted path(s) for game {self.game_id}")
        self.accept()


from ui.dialogs.search_flow import SearchFlowMixin


# The executable picker moved to ui/widgets/file_pickers so the scan and
# manual-path dialogs get the identical shortcut-aware behaviour.
from ui.widgets.file_pickers import ExePickerDialog as _ExePickerDialog  # noqa: E402


class _ExeVersionMenuRow(QWidget):
    """One row of the exe ▾ version menu: the version label + path on the
    left, an inline trash icon on the right for every row but the current
    primary's. A QWidgetAction's default widget, not a plain QAction —
    a plain action only has one click meaning for the whole row, and this
    needs two independent ones (apply the row, or delete it) that must
    never trigger each other."""
    apply_requested = Signal()
    delete_requested = Signal()
    split_requested = Signal()

    def __init__(self, version: str, path: str, is_primary: bool, parent=None):
        super().__init__(parent)
        # A bare QWidget does not paint its own QSS `background` at all
        # without this — confirmed that's exactly why the row rendered as
        # an unstyled black rectangle: no attribute means Qt falls back to
        # the OS/style default palette (near-black under a dark desktop
        # theme) regardless of what this stylesheet says, on top of which
        # the row's own text failed to read as anything but equally dark —
        # "black on black". WA_StyledBackground is the fix for the first
        # half; the second half is not trusting descendant-selector
        # cascading through a QWidgetAction-hosted widget at all — every
        # child below sets its OWN colour directly instead (_apply_colors),
        # and hover is tracked in Python (enter/leaveEvent), not via a
        # QSS :hover pseudo-state, for the same reason.
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setObjectName("exe_version_menu_row")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._is_primary = is_primary
        self._version = version
        self._path = path

        row = QHBoxLayout(self)
        row.setContentsMargins(12, 6, 6, 6)
        row.setSpacing(8)
        self._lbl = QLabel()
        # Ignored, not the QLabel default (Preferred): a label otherwise
        # reports ITS OWN TEXT's natural width as its sizeHint, which the
        # layout then honours as a MINIMUM — confirmed directly that this
        # made the row (and the whole menu, whose width comes FROM these
        # rows) grow to fit the longest untouched path instead of ever
        # letting _refresh_label_text's own eliding constrain anything;
        # the width it elides against was circularly driven by whatever
        # text it last held. Ignored lets the layout shrink it to
        # whatever's actually available, which is the whole point here.
        self._lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        row.addWidget(self._lbl, 1)
        self._check = None
        if is_primary:
            self._check = QLabel("✓")
            row.addWidget(self._check)
        else:
            from PySide6.QtWidgets import QToolButton
            # 🔀 before the trash: this version was added by mistake and is
            # really another game — split it off instead of deleting it.
            split = QToolButton()
            split.setText("🔀")
            split.setAutoRaise(True)
            split.setCursor(Qt.CursorShape.PointingHandCursor)
            split.setToolTip(t('add_game.exe_split_version_hint'))
            # The row itself turns accent while the pointer is on it, so an
            # accent hover here drew nothing: the chip takes the row's resting
            # colour instead, which reads against it.
            split.setStyleSheet(
                "QToolButton{border:none;background:transparent;border-radius:4px;padding:2px;}"
                f"QToolButton:hover{{background:{palette('bg_card')};}}"
            )
            split.clicked.connect(self._on_split_clicked)
            row.addWidget(split)
            trash = QToolButton()
            trash.setText("\U0001f5d1")
            trash.setAutoRaise(True)
            trash.setCursor(Qt.CursorShape.PointingHandCursor)
            trash.setToolTip(t('add_game.exe_remove_version_hint'))
            # A background swap on hover, not a text-color one: 🗑 renders
            # as a full-colour emoji glyph on Windows (Segoe UI Emoji has
            # its own baked-in colour table), which ignores a QSS `color`
            # change entirely — confirmed the same reasoning already
            # applies elsewhere in this app (#icon_btn's OWN hover rule
            # changes background-color, same glyph-color limitation). A
            # red-tinted background reads as "delete" regardless.
            trash.setStyleSheet(
                "QToolButton{border:none;background:transparent;border-radius:4px;padding:2px;}"
                f"QToolButton:hover{{background:{palette('error')};}}"
            )
            trash.clicked.connect(self._on_trash_clicked)
            row.addWidget(trash)
        self._suppress_apply = False
        self._apply_colors(hover=False)
        self._refresh_label_text()

    def _refresh_label_text(self):
        """Version prefix kept whole, the path elided to whatever's left
        of the label's OWN actual width — computed here instead of a
        fixed "last 2 components" guess, so a row that has a lot of
        genuinely spare width (the menu is sized to the whole exe field,
        see _show_exe_version_menu) shows more of the path instead of
        leaving that width empty next to a short, arbitrarily-truncated
        snippet. Elided from the LEFT: the end of an absolute path (the
        exe's own folder and filename) is the meaningful part, same
        reasoning the old fixed-component version already used."""
        prefix = f"{self._version}  —  " if self._version else ""
        fm = self._lbl.fontMetrics()
        avail = max(0, self._lbl.width() - fm.horizontalAdvance(prefix))
        elided = fm.elidedText(self._path, Qt.TextElideMode.ElideLeft, avail)
        self._lbl.setText(prefix + elided)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._refresh_label_text()

    def _apply_colors(self, hover: bool):
        # bg_card, not 'transparent', at rest: confirmed directly that
        # WA_StyledBackground turns "transparent" into an opaque near-black
        # fallback instead of true pass-through to the menu behind it —
        # the widget starts participating in the style's own paint system
        # the moment that attribute is set, and "nothing to paint" isn't
        # one of the options it falls back to. bg_card matches the SAME
        # colour _new_small_menu already gives the surrounding QMenu, so
        # painting it explicitly here looks identical to true transparency
        # would have, without depending on semantics that don't hold.
        bg = palette('accent') if hover else palette('bg_card')
        fg = palette('accent_text') if hover else palette('text')
        weight = "font-weight:600;" if self._is_primary else "font-weight:400;"
        self.setStyleSheet(f"#exe_version_menu_row{{background:{bg};border-radius:6px;}}")
        self._lbl.setStyleSheet(
            f"color:{fg};background:transparent;font-size:{scaled(11, self)}px;{weight}")
        if self._check is not None:
            self._check.setStyleSheet(f"color:{fg};background:transparent;font-weight:700;")

    def enterEvent(self, event):
        self._apply_colors(hover=True)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._apply_colors(hover=False)
        super().leaveEvent(event)

    def _on_trash_clicked(self):
        self._suppress_apply = True
        self.delete_requested.emit()

    def _on_split_clicked(self):
        self._suppress_apply = True
        self.split_requested.emit()

    def mouseReleaseEvent(self, event):
        if not self._suppress_apply and self.rect().contains(event.pos()):
            self.apply_requested.emit()
        super().mouseReleaseEvent(event)


class AddGameDialog(SearchFlowMixin, QDialog):
    game_added = Signal(object)   # GameEntry
    # An edit changed what the game's backups are made of (save paths, ticked
    # folders or files, which install it points at): game id, what changed.
    # Emitted at the very end of the save, once the exclusions are on disk.
    config_changed = Signal(str, str)
    # (game id, what): the edit changed something the provider or another PC should hear of that
    # a backup does not carry - "name" (the title and with it the backup folder; only when no
    # backup follows, which would carry it) and/or "details" (developer, year, tags, languages,
    # description, category, store links, engine, reviews: they live in the library, and travel
    # with the exported configuration, not with a game's saves).
    details_changed = Signal(str, str)
    search_finished = Signal(object, object)  # list[GameInfo] | GameInfo | None, error
    # gen, reachable — primary-page probe finished off the GUI thread
    primary_reachability_done = Signal(int, bool)
    _placeholder_signal = Signal(str)
    # Closed with ✕ while exe/web search still runs — keep working, reopen
    # from the sidebar (same idea as GameSearchPanel).
    shelved = Signal()
    # Background work finished while the dialog was shelved (sidebar tip).
    background_idle = Signal()
    # Sidebar status dot: "running" | "done" | "failed"
    background_status_changed = Signal(str)
    # Save with pictures still coming: they carry on without this dialog, into the
    # game just stored (see LatePictures). Whoever opened the dialog takes it from here.
    pictures_detached = Signal(object)
    # generation, {(from folder, to folder): covered} - the saves of a picked version compared off the GUI thread
    _switch_checked = Signal(int, object)
    # game id: the card of a game that is not installed was saved beside its saves (see _save_archived_card)
    archived_saved = Signal(str)

    def __init__(self, name: str = "", exe_path: str = "",
                 entry: Optional[GameEntry] = None, parent=None, archived=None):
        super().__init__(parent)
        # A game that is not installed (core.archive_games.ArchivedGame): the dialog edits its card beside its
        # saves, and Save writes that and nothing else - see _save_archived_card.
        self._archived = archived
        self._detect_worker: Optional[DetectWorker] = None
        self._detection_in_progress = False
        self._cancel_event = threading.Event()
        self._exe_resolve_active = False
        self._web_search_active = False
        self._pending_search_payload = None  # (result, error) while shelved
        self._force_close = False  # True for Accept / Cancel — never shelve those
        self._i18n_hooked = False  # language_changed connection made (guards disconnect)
        self._bg_notice_status = ""  # running | done | failed
        self._bg_work_kind = ""  # exe | search | detect — sidebar label while shelved
        self._save_paths: list[str] = []   # current path list
        # Rows the user trashed (✕) in this dialog session. Kept locally and
        # written to the ignored-paths store on Save, so Cancel discards them
        # and a delete-then-re-add nets out to nothing.
        self._removed_paths: list[str] = []
        self._image_path: Optional[str] = None
        self._image_url_cache: dict[str, str] = {}  # API image URL → local cached path
        self._image_path_to_url: dict[str, str] = {}  # reverse: local cached path → URL
        self._editing_entry: Optional[GameEntry] = entry
        # Staged extra exe paths ({path: label}), like _save_paths/_removed_paths
        # above — edited locally in this session, only written onto the entry
        # (new or existing) on Save, so Cancel discards any additions/removals.
        self._exe_versions: dict[str, str] = dict(
            (entry.exe_path_versions or {}) if entry else {})
        # Versions typed in the version chip: {exe path: version} ("" while no exe is set), staged like
        # everything else here - Save writes them (_staged_version_overrides), Cancel drops them.
        self._version_overrides: dict[str, str] = dict(
            (getattr(entry, "version_overrides", None) or {}) if entry else {})
        # Versions marked 🔀 in the version menu: (exe path, label), each made
        # into a library card of its own on Save — like the dict above, nothing
        # is done until then.
        self._exe_splits: list[tuple] = []
        # Cards picked in the "merge another card into this one" list: (game id, name), each absorbed
        # into this card on Save (core.merge_cards) - nothing is done until then, as with the splits.
        self._merges: list[tuple] = []
        # A merge on Save touched cards that had been in the cloud: the host syncs the surviving one.
        self._merge_cloud = False
        # Save folders moved on screen by switching version: {original: current},
        # and the chain each new one belongs to. Save reads them back so the
        # save data still follows the move (see _carry_saves_after_exe_change).
        self._ui_moved: dict[str, str] = {}
        self._ui_chains: dict[str, str] = {}
        # What Save will do with the save data of a version switched to, decided when it
        # was picked (see _stage_switch_saves): {(from folder, to folder): "copy" | "same"
        # | "differs"}, and for the ones that differ the answer - "merge" or "keep".
        self._switch_state: dict = {}
        self._switch_choice: dict = {}
        self._switch_gen = 0                # bumped for every staging: an answer for an earlier one is dropped
        self._switch_checking: set = set()  # pairs whose saves are being compared just now
        self._switch_checked.connect(self._on_switch_checked)
        self._created_icon_dirs: set[Path] = set()  # Track icon dirs created during this session
        # The files THIS session wrote into the icon cache (a picture that was
        # already there writes none). Cancel removes these and only these — the
        # folder also holds what earlier sessions saved.
        self._session_new_files: set[str] = set()
        # The pictures ticked in the merge dialog (covers and screenshots), fetched
        # in the background by a batch of their own and only ever ADDED to the
        # carousel. None until the first is asked for; handed on at Save, if any
        # are still coming (see _detach_pictures).
        self._pictures: Optional[PictureBatch] = None
        self._extra_total = 0
        self._extra_failed = 0
        # Which picture a cover may still take over: the one on show when the batch
        # began, then each cover that took its place. Anything else on show means
        # the person chose it, and a cover arriving later leaves it be.
        self._cover_seen: Optional[str] = None
        self._cover_rank = -1
        # A new game's cache folder is named after what is typed in the name and exe
        # fields; once typing pauses, the pictures follow it (see _follow_icon_folder).
        self._icon_folder_timer = QTimer(self)
        self._icon_folder_timer.setSingleShot(True)
        self._icon_folder_timer.setInterval(500)
        self._icon_folder_timer.timeout.connect(self._follow_icon_folder)
        self._session_initial_image_path: Optional[str] = None  # Image at dialog open (set on first search)
        self._session_image_captured: bool = False               # Guards the one-time capture above
        self._shortcut_name: Optional[str] = None  # Name extracted from shortcut filename
        self._shortcut_dir: Optional[str] = None  # Directory containing the shortcut
        # Pre-search form snapshot; refreshed by _web_search on every search.
        # Initialized here because the candidate picker's flow (which reads
        # them) can run without a fresh _web_search.
        self._original_name: str = ""
        self._original_desc: str = ""
        self._original_image_path: Optional[str] = None
        self._original_image_url: Optional[str] = None
        # Reviews are edited in their own window and only written back on
        # Save, so a cancelled dialog leaves the stored ones untouched.
        self._reviews: list[dict] = [dict(r) for r in
                                     (getattr(entry, "reviews", None) or [])]

        self.setWindowTitle(t("library.archived_card_title") if archived is not None
                            else t("add_game.title") if not entry else t("library.edit"))
        # Native HWND paints COLOR_WINDOW (often white) before QSS — seed the
        # palette so the first mapped frame matches the theme background.
        self._apply_window_chrome()
        # WindowModal, NOT ApplicationModal: the dialog must block only the
        # main window. ApplicationModal froze input on EVERY app window —
        # including the in-game overlay, so an unknown-game notification
        # arriving while add/edit was open couldn't be clicked (see the
        # same rule in ui/modal_helpers.py).
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self.setAcceptDrops(True)

        # Shell only (title + chrome). Form sections + populate run as
        # QTimer chunks after show — same idea as library / save-editor rows.
        self._ui_ready = False
        self._build_gen = 0
        self._deferred_busy = None
        self._pending_init_name = name
        self._pending_init_exe = exe_path
        self._populate_queue: list = []
        self._build_shell()

    def _build_shell(self):
        """Title chrome only — enough to show the window immediately."""
        self._root_layout = QVBoxLayout(self)
        self._root_layout.setSpacing(8)
        self._root_layout.setContentsMargins(16, 12, 16, 12)
        self._title_lbl = QLabel(self.windowTitle())
        self._title_lbl.setObjectName("add_dialog_title")
        self._root_layout.addWidget(self._title_lbl)
        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        self._root_layout.addWidget(sep)
        # Body scroll: off when resize fits; H/V AsNeeded only when capped
        # (low-res). Path list keeps its own list scroll for many rows.
        self._body_scroll = QScrollArea()
        self._body_scroll.setWidgetResizable(True)
        self._body_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._body_host = QWidget()
        self._body_host.setObjectName("transparent_bg")
        self._body_layout = QVBoxLayout(self._body_host)
        self._body_layout.setSpacing(8)
        self._body_layout.setContentsMargins(0, 0, 0, 0)
        self._body_scroll.setWidget(self._body_host)
        self._root_layout.addWidget(self._body_scroll, 1)
        # Soft shell floor until async sections exist; _fit_to_content grows
        # to the real footprint. Keep scroll bars off until then.
        self.setMinimumHeight(860)
        self._panel_size = apply_adaptive_dialog_size(self, min_w=680, min_h=860, prefer_w=680, prefer_h=860)
        mediate_panel_scroll(self._body_scroll, capped_w=False, capped_h=False)


    def show_and_build(self):
        """Show the shell at content-min size, then build sections."""
        self._apply_window_chrome()
        self.setMinimumHeight(860)
        self.resize(max(self.width(), 680), max(self.height(), 860))
        self._panel_size = apply_adaptive_dialog_size(self, min_w=680, min_h=860, prefer_w=680, prefer_h=860)
        if hasattr(self, "_body_scroll"):
            mediate_panel_scroll(self._body_scroll, capped_w=False, capped_h=False)
        self._center_on_parent()
        # The folders this panel writes to, and the program files, are looked over as it opens (a
        # cleaning tool may have been through since SaveSync last needed them): see ui.data_guard.
        from ui import data_guard
        data_guard.request("add_edit")
        self.show_settled()
        self._start_async_build()


    def _fit_to_content(self):
        """Resize-first; re-mediate scroll from live viewport vs content."""
        self._body_layout.activate()
        paths_h = getattr(self, "_PATHS_FLOOR", 100)
        if hasattr(self, "_paths_scroll"):
            self._paths_scroll.setMinimumHeight(paths_h)

        body_hint = self._body_layout.sizeHint()
        body_min = self._body_layout.minimumSize()
        body_w = max(body_hint.width(), body_min.width(), 640)
        body_h = max(body_hint.height(), body_min.height())

        m = self._root_layout.contentsMargins()
        spacing = self._root_layout.spacing()
        title_h = max(22, self._title_lbl.sizeHint().height())
        footer_h = scaled(44, self, min_px=40)
        chrome_h = m.top() + m.bottom() + title_h + footer_h + spacing * 3 + 10
        prefer_w = max(680, body_w + m.left() + m.right() + 8)
        # Vertical slack: ensure full visibility of backup settings and all form sections
        prefer_h = max(body_h + chrome_h + scaled(80, self, min_px=64), 860)

        self._panel_size = apply_adaptive_dialog_size(
            self, min_w=680, min_h=prefer_h,
            prefer_w=prefer_w, prefer_h=prefer_h,
            max_width_frac=0.94, max_height_frac=0.96)

        # Prefer remembered manual size when it still fits the host and is at least prefer_h
        if restore_dialog_geometry(self):
            if self.height() < prefer_h:
                self.resize(self.width(), prefer_h)
            from ui.helpers import dialog_host_geometry, DialogSizeResult
            host = dialog_host_geometry(self)
            if host is not None:
                max_w = int(host.width() * 0.94)
                max_h = int(host.height() * 0.96)
                self._panel_size = DialogSizeResult(
                    self.width(), self.height(),
                    self.width() >= max_w - 2, self.height() >= max_h - 2,
                    prefer_w, prefer_h)
        hook_dialog_geometry_save(self)
        self.setMinimumHeight(min(prefer_h, 860))
        self.resize(max(self.width(), prefer_w), max(self.height(), prefer_h))
        self._center_on_parent()

        # Prefer live viewport caps so narrowing the window later still
        # enables H scroll instead of clipping icon/chrome buttons. The V
        # policy is ALWAYS AsNeeded: minimumSizeHint is optimistic (sections
        # like the tags/URL strips report small minima), so a capped dialog
        # could clip the last rows with no scrollbar to reach them — the
        # "dialog cut off" report. AsNeeded shows a bar only when the content
        # really overflows, so a fitting dialog still gets none.
        from ui.helpers import page_scroll_caps, mediate_panel_scroll
        cw, _ch = page_scroll_caps(self._body_scroll)
        mediate_panel_scroll(self._body_scroll, capped_w=cw, capped_h=True)
        if hasattr(self, "_paths_scroll"):
            mediate_page_scroll(self._paths_scroll, list_content=True)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if getattr(self, "_ui_ready", False):
            QTimer.singleShot(0, self._remediate_add_scrolls)

    def _remediate_add_scrolls(self):
        if hasattr(self, "_body_scroll"):
            # Same rule as _fit_to_content: H follows the live viewport caps,
            # V is always AsNeeded so a shrunken dialog can never cut off
            # its last rows without a scrollbar.
            from ui.helpers import page_scroll_caps, mediate_panel_scroll
            cw, _ch = page_scroll_caps(self._body_scroll)
            mediate_panel_scroll(self._body_scroll, capped_w=cw, capped_h=True)
        if hasattr(self, "_paths_scroll"):
            mediate_page_scroll(self._paths_scroll, list_content=True)

    def _center_on_parent(self):
        parent = self.parentWidget()
        if parent is not None and parent.isVisible():
            geo = self.frameGeometry()
            geo.moveCenter(parent.frameGeometry().center())
            self.move(geo.topLeft())
        else:
            from PySide6.QtGui import QGuiApplication
            screen = QGuiApplication.primaryScreen()
            if screen is not None:
                geo = self.frameGeometry()
                geo.moveCenter(screen.availableGeometry().center())
                self.move(geo.topLeft())


    def _stop_deferred_busy(self):
        busy = getattr(self, "_deferred_busy", None)
        if busy is not None:
            try:
                busy.close()
            except Exception:
                pass
            self._deferred_busy = None

    def _cancel_build(self):
        """Stop the in-flight section build — what Cancel on the
        please-wait sheet actually means, not just dismissing the sheet
        while the QTimer chain keeps quietly stepping the generator."""
        self._build_gen += 1
        self._build_iter = None
        self._stop_deferred_busy()

    def _start_async_build(self):
        self._build_gen += 1
        gen = self._build_gen
        self._ui_ready = False
        self._stop_deferred_busy()
        if self.isVisible():
            from ui.widgets.busy_overlay import DeferredBusy
            self._deferred_busy = DeferredBusy(
                self, t("common.please_wait"), delay_ms=0)
            self._deferred_busy.set_on_cancel(self._cancel_build)
        self._build_iter = self._build_sections()
        QTimer.singleShot(0, lambda g=gen: self._async_build_step(g))

    def _async_build_step(self, gen: int):
        if gen != self._build_gen:
            return
        try:
            next(self._build_iter)
        except StopIteration:
            self._on_ui_sections_done(gen)
            return
        except Exception as e:
            logger.exception(f"Add-game section build failed: {e}")
            self._stop_deferred_busy()
            return
        QTimer.singleShot(0, lambda g=gen: self._async_build_step(g))

    def _on_ui_sections_done(self, gen: int):
        if gen != self._build_gen:
            return
        self._update_reviews_btn()
        from i18n import get_engine as _get_i18n
        try:
            _get_i18n().language_changed.connect(self._on_language_changed)
            self._i18n_hooked = True
        except Exception:
            pass
        self._placeholder_signal.connect(self._exe_edit.setPlaceholderText)
        self.search_finished.connect(self._on_search_finished)
        self.primary_reachability_done.connect(self._on_primary_reachability_done)
        self._queue_initial_populate()
        if not self._populate_queue:
            self._finish_async_open(gen)
            return
        QTimer.singleShot(0, lambda g=gen: self._async_populate_step(g))

    def _queue_initial_populate(self):
        """Break entry/name seeding into small jobs (path rows especially)."""
        self._populate_queue = []
        entry = self._editing_entry
        name = self._pending_init_name or ""
        exe_path = self._pending_init_exe or ""
        if entry:
            self._populate_queue.append(lambda: self._populate_entry_fields(entry))
            paths = list(entry.save_paths or [])
            for p in paths:
                self._populate_queue.append(
                    lambda path=p: self._add_path(path, detected=False))
            self._populate_queue.append(lambda: self._populate_entry_media(entry))
            self._populate_queue.append(lambda: self._populate_entry_meta(entry))
        else:
            self._populate_queue.append(
                lambda: self._populate_new_game(name, exe_path))

    def _async_populate_step(self, gen: int):
        if gen != self._build_gen:
            return
        queue = self._populate_queue
        if not queue:
            self._finish_async_open(gen)
            return
        from core.concurrency import library_insert_chunk_size
        cs = library_insert_chunk_size()
        chunk_n = cs if cs > 0 else 16
        chunk = queue[:chunk_n]
        del queue[:chunk_n]
        for job in chunk:
            if gen != self._build_gen:
                return
            try:
                job()
            except Exception as e:
                logger.debug(f"Add-game populate step failed: {e}")
        if queue:
            QTimer.singleShot(0, lambda g=gen: self._async_populate_step(g))
            return
        self._finish_async_open(gen)

    def _finish_async_open(self, gen: int):
        if gen != self._build_gen:
            return
        self._populate_queue = []
        self._ui_ready = True
        self._apply_engine_width()
        if hasattr(self, "_tag_container"):
            try:
                self._repin_tag_strip_width()
            except Exception:
                pass
        if hasattr(self, "_url_container"):
            try:
                self._repin_url_strip_width()
            except Exception:
                pass
        # Content-min size once fields exist — fit BEFORE hiding busy overlay
        self._fit_to_content()
        self._stop_deferred_busy()
        if hasattr(self, "_add_btn"):
            self._add_btn.setEnabled(True)


    def _populate_entry_fields(self, entry: GameEntry):
        # What the card launched as it came in: a target the player sets or
        # changes here is theirs (see _approve_own_launch_targets); one they
        # only saw again while editing the tags is not approved by that.
        self._launch_targets_at_open = {
            (x or "").strip().casefold() for x in (entry.exe_path, entry.appid) if x}
        self._version_overrides = dict(getattr(entry, "version_overrides", None) or {})
        self._exe_edit.blockSignals(True)
        self._name_edit.setText(self._clean_tag(entry.name))
        from core.resolvers import is_launcher_url as _is_lurl_edit
        _exe_load = entry.exe_path or ""
        if _exe_load and _is_lurl_edit(_exe_load):
            if not entry.appid:
                self._appid_edit.setText(_exe_load)
            self._exe_edit.setText("")
        else:
            self._exe_edit.setText(_exe_load)
        self._exe_edit.blockSignals(False)
        # blockSignals above deliberately skips _on_exe_changed (no re-detect
        # of image/engine on a plain load) — but that also skips the version
        # readout, the Browse/"+" label, and the ▾/⭐/🗑 version controls it
        # updates, none of which have any such reason to stay stale here —
        # an existing multi-version entry loaded straight into an empty,
        # freshly-built row otherwise leaves those controls exactly as they
        # were before there was anything to show (see _sync_exe_add_btn_label).
        self._update_exe_version_label()
        self._sync_exe_add_btn_label(self._exe_edit.text().strip())
        if entry.appid:
            self._appid_edit.setText(entry.appid)
        backup_interval_min = round(entry.backup_interval_sec / 60)
        self._backup_interval_spin.setValue(max(1, backup_interval_min))
        self._auto_backup_cb.setChecked(entry.auto_backup_enabled)
        self._add_btn.setText(t("common.save_changes"))

    def _populate_entry_media(self, entry: GameEntry):
        if entry.exe_path:
            _gf = get_install_folder_name(
                entry.exe_path or "", entry.name, entry.id,
                entry.computed_folder_name)
            _ensure_cache_compressed(_ICON_CACHE_DIR / _gf)
        _icon = entry.icon_path
        if _icon and not Path(_icon).exists():
            _jpg_alt = Path(_icon).with_suffix(".jpg")
            if _jpg_alt.exists():
                _icon = str(_jpg_alt)
        if _icon and Path(_icon).exists():
            self._image_path = _icon
            self._update_image_preview(_icon)
        all_imgs = []
        if entry.exe_path:
            from ui.widgets.game_items import _find_all_game_images
            all_imgs = _find_all_game_images(entry)
        seen = set()
        all_imgs = [x for x in all_imgs if not (x in seen or seen.add(x))]
        if all_imgs:
            self._detected_images = all_imgs
            if _icon and Path(_icon).exists():
                self._image_path = _icon
                self._current_image_idx = 0
            elif self._image_path and self._image_path in all_imgs:
                self._current_image_idx = all_imgs.index(self._image_path)
            else:
                self._current_image_idx = 0
                self._image_path = all_imgs[0]
            if self._image_path:
                self._update_image_preview(self._image_path)
                self._update_nav_buttons()

    def _populate_entry_meta(self, entry: GameEntry):
        if entry.description:
            self._desc_edit.setPlainText(self._clean_tag(entry.description))
        if entry.category:
            for i in range(self._category_combo.count()):
                if self._category_combo.itemData(i) == entry.category:
                    self._category_combo.setCurrentIndex(i)
                    break
        if entry.tags:
            self._tags = self._split_tag_text(entry.tags)
            self._rebuild_tag_chips()
        self._set_languages(getattr(entry, "languages", None))
        _stored_engine = (getattr(entry, "engine", "") or "").strip()
        if _stored_engine:
            self._set_engine(_stored_engine, from_user=True)
        elif entry.exe_path:
            self._detect_engine_from_exe(entry.exe_path)
        if getattr(entry, "developer", None):
            self._developer_edit.setText(self._clean_tag(entry.developer))
        if getattr(entry, "release_year", None):
            self._year_edit.setText(entry.release_year)
        if getattr(entry, "store_url", None) and entry.store_url:
            urls = [u.strip() for u in entry.store_url.split(",") if u.strip()]
            self._store_urls = urls
            self._rebuild_url_chips()
        _saved_src = getattr(entry, "info_source", "") or ""
        _applied: list[str] = []
        _base = (_saved_src or "").split("+")[0]
        if _base:
            _applied.append(_base)
        for _r in (getattr(entry, "reviews", None) or []):
            if not isinstance(_r, dict):
                continue
            _rs = (_r.get("source") or "").split("+")[0]
            if _rs and _rs not in ("user", "web") and _rs not in _applied:
                _applied.append(_rs)
        for _u in (getattr(self, "_store_urls", None) or []):
            _us = self._source_from_url(_u) if hasattr(self, "_source_from_url") else ""
            if _us and _us not in _applied:
                _applied.append(_us)
        if _saved_src or _applied:
            self._enrichment_source_fingerprint = {
                "source": _saved_src,
                "content": (
                    (entry.description or "") + " " +
                    (getattr(entry, "developer", "") or "") + " " +
                    (getattr(entry, "release_year", "") or "")
                ).strip(),
                "applied": _applied,
            }

    def _populate_new_game(self, name: str, exe_path: str):
        if name:
            if exe_path:
                try:
                    from core.save_detector import derive_display_name, GENERIC_EXE_STEMS
                    from core.resolvers import is_launcher_url as _is_lurl
                    if name.strip().lower() in GENERIC_EXE_STEMS and not _is_lurl(exe_path):
                        _better = derive_display_name(exe_path)
                        if _better:
                            name = _better
                except Exception:
                    pass
            self._name_edit.setText(name)
        if exe_path:
            from core.resolvers import is_launcher_url
            if is_launcher_url(exe_path):
                self._appid_edit.setText(exe_path)
                if name:
                    self._shortcut_name = name
                QTimer.singleShot(
                    0, lambda _url=exe_path: self._resolve_exe_from_url_async(_url))
                if name:
                    self._detect_btn.setEnabled(True)
            else:
                self._exe_edit.setText(exe_path)
                self._detect_btn.setEnabled(True)
                self._auto_detect_image(exe_path)

    def _build_sections(self):
        """Yield between major form sections so the event loop can paint."""
        layout = self._body_layout
        top_row = QHBoxLayout()
        top_row.setSpacing(16)

        # Cover image selector with left/right navigation
        img_col = QVBoxLayout()
        img_col.setSpacing(6)

        # Image preview with nav arrows overlay
        img_nav_row = QHBoxLayout()
        img_nav_row.setSpacing(2)

        from ui.styles.arrow_icons import chevron_button_style as _chevron_btn
        self._img_prev_btn = QPushButton("")
        self._img_prev_btn.setFixedSize(scaled(22, self), scaled(56, self))
        self._img_prev_btn.setToolTip(t('add_game.previous_image'))
        self._img_prev_btn.setStyleSheet(
            _chevron_btn("left", extra=f"border-color:{palette('border_hover')};")
        )
        self._img_prev_btn.setEnabled(False)
        self._img_prev_btn.clicked.connect(self._prev_image)

        self._img_preview_container = QFrame()
        _pw, _ph = scaled(90, self), scaled(56, self)
        self._img_preview_container.setFixedSize(_pw, _ph)
        self._img_preview_container.setObjectName("img_preview_frame")
        # Use a QStackedLayout so the trash icon overlays the preview
        from PySide6.QtWidgets import QStackedLayout
        img_preview_layout = QStackedLayout(self._img_preview_container)
        img_preview_layout.setStackingMode(QStackedLayout.StackingMode.StackAll)
        img_preview_layout.setContentsMargins(0, 0, 0, 0)

        self._img_preview = QLabel()
        self._img_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._img_preview.setText("🎮")
        self._img_preview.setCursor(Qt.CursorShape.PointingHandCursor)
        self._img_preview.setToolTip(t('add_game.image_click_expand'))
        img_preview_layout.addWidget(self._img_preview)
        self._img_preview_container.setCursor(Qt.CursorShape.PointingHandCursor)
        self._img_preview_container.mousePressEvent = lambda e: self._show_image_modal()

        # Trash overlay — small icon at top-right of preview, cache images only
        self._img_trash_overlay = QPushButton("🗑", self._img_preview_container)
        _tw = scaled(20, self)
        self._img_trash_overlay.setFixedSize(_tw, _tw)
        self._img_trash_overlay.move(_pw - _tw - scaled(2, self), scaled(2, self))
        self._img_trash_overlay.setCursor(Qt.CursorShape.PointingHandCursor)
        self._img_trash_overlay.setToolTip(t('add_game.remove_image_tooltip'))
        self._img_trash_overlay.setObjectName("img_trash_btn")
        self._img_trash_overlay.setVisible(False)
        self._img_trash_overlay.clicked.connect(self._remove_current_image_from_carousel)
        # Keep the preview on top of the stacked widget
        img_preview_layout.setCurrentIndex(1)

        self._img_next_btn = QPushButton("")
        self._img_next_btn.setFixedSize(scaled(22, self), scaled(56, self))
        self._img_next_btn.setToolTip(t('add_game.next_image') if t('add_game.next_image') != 'add_game.next_image' else "Next image")
        self._img_next_btn.setStyleSheet(
            _chevron_btn("right", extra=f"border-color:{palette('border_hover')};")
        )
        self._img_next_btn.setEnabled(False)
        self._img_next_btn.clicked.connect(self._next_image)

        img_nav_row.addWidget(self._img_prev_btn)
        img_nav_row.addWidget(self._img_preview_container)
        img_nav_row.addWidget(self._img_next_btn)

        # Image counter label (e.g. "2 / 5")
        self._img_counter = QLabel()
        self._img_counter.setObjectName("img_counter")
        self._img_counter.setAlignment(Qt.AlignmentFlag.AlignCenter)

        img_btn_row = QHBoxLayout()
        img_btn_row.setSpacing(4)
        self._img_add_btn = QPushButton("📷")
        self._img_add_btn.setObjectName("img_tool_btn")
        self._img_add_btn.setFixedSize(scaled(40, self), scaled(26, self))
        self._img_add_btn.setToolTip(t('add_game.set_custom_image'))
        self._img_add_btn.clicked.connect(self._browse_image)
        self._img_folder_btn = QPushButton("📂")
        self._img_folder_btn.setObjectName("img_tool_btn")
        self._img_folder_btn.setFixedSize(scaled(40, self), scaled(26, self))
        self._img_folder_btn.setToolTip(t('add_game.open_cache_folder'))
        self._img_folder_btn.clicked.connect(self._open_image_cache_folder)
        img_btn_row.addWidget(self._img_add_btn)
        img_btn_row.addWidget(self._img_folder_btn)
        img_col.addLayout(img_nav_row)
        img_col.addWidget(self._img_counter)
        img_col.addLayout(img_btn_row)
        top_row.addLayout(img_col)

        # Detected images list for navigation
        self._detected_images: list[str] = []
        self._current_image_idx: int = -1

        # Name + exe + game id — fixed row heights so a short dialog never
        # stacks/crushes these identity fields on top of each other.
        right_col = QVBoxLayout()
        right_col.setSpacing(8)
        _field_h = scaled(30, self, min_px=28)

        name_lbl = QLabel(t("add_game.name"))
        name_lbl.setObjectName("form_field_lbl")
        name_lbl.setFixedHeight(scaled(16, self, min_px=14))
        name_row = QHBoxLayout()
        self._name_edit = QLineEdit()
        self._name_edit.setPlaceholderText(t('add_game.name_placeholder'))
        self._name_edit.setFixedHeight(_field_h)
        self._name_edit.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._name_edit.setMinimumWidth(scaled(160, self, min_px=120))
        self._name_edit.textChanged.connect(self._on_name_changed)
        _web_w = scaled(48, self, min_px=40)
        self._web_search_btn = QPushButton("🌐")
        self._web_search_btn.setToolTip(t('add_game.web_search'))
        self._web_search_btn.setFixedSize(_web_w, _field_h)
        lock_min_size(self._web_search_btn, _web_w, _field_h,
                      policy_h=QSizePolicy.Policy.Fixed,
                      policy_v=QSizePolicy.Policy.Fixed)
        self._web_search_btn.setEnabled(False)
        self._web_search_btn.clicked.connect(self._web_search)
        name_row.addWidget(self._name_edit, 1)
        name_row.addSpacing(2)
        name_row.addWidget(self._web_search_btn)
        right_col.addWidget(name_lbl)
        right_col.addLayout(name_row)

        # Web-search candidates (one distinct title or several) are now
        # reviewed through CandidatePreviewDialog, a popup opened by
        # _show_search_candidates() — see that method. No inline bar to
        # build here any more.

        # Engine sits beside the "Game Executable" label (not on the path
        # row): the path line stays path + Browse, full width.
        exe_col = QVBoxLayout()
        exe_col.setSpacing(3)
        self._exe_lbl = QLabel(t("add_game.exe_path"))
        self._exe_lbl.setObjectName("form_field_lbl")
        self._exe_lbl.setFixedHeight(scaled(16, self, min_px=14))
        self._engine_user_edited = False
        self._engine_fit_deferred = False
        self._engine_edit = QLineEdit()
        self._engine_edit.setPlaceholderText(t("common.unknown"))
        self._engine_edit.setToolTip(t("add_game.engine_tooltip"))
        self._engine_edit.setFixedHeight(scaled(22, self, min_px=20))
        self._engine_edit.setSizePolicy(
            QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        # Pixel size (not point size) so metrics match the QSS font-size:11px.
        _eng_font = self._engine_edit.font()
        _eng_font.setPixelSize(11)
        _eng_font.setWeight(QFont.Weight.DemiBold)
        self._engine_edit.setFont(_eng_font)
        self._engine_edit.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self._engine_edit.setStyleSheet(
            f"QLineEdit{{background:{palette('bg_elevated')};color:{palette('text')};"
            f"border:1px solid {palette('border_hover')};border-radius:4px;"
            f"padding:1px 8px;font-size:{scaled(11, self)}px;font-weight:600;}}"
            f"QLineEdit:focus{{border-color:{palette('accent')};}}"
        )
        self._engine_edit.textChanged.connect(self._fit_engine_width)
        self._engine_edit.textEdited.connect(self._on_engine_edited)
        self._fit_engine_width()
        # The version of the exe currently in the exe field — just the version
        # token itself (not the title), so switching which exe is primary
        # (Browse/Overwrite) says which version that is without having to read
        # the raw path. Read off the folders and the exe's name, and editable
        # like Engine beside it: what the user types is kept for THAT exe
        # (self._version_overrides) and wins over the one read; emptied, the
        # one read comes back. Updated in _on_exe_changed.
        self._exe_version_lbl = QLineEdit()
        self._exe_version_lbl.setMaxLength(80)
        self._exe_version_lbl.setFixedHeight(scaled(22, self, min_px=20))
        self._exe_version_lbl.setSizePolicy(
            QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        _ver_font = self._exe_version_lbl.font()
        _ver_font.setPixelSize(11)
        _ver_font.setWeight(QFont.Weight.DemiBold)
        self._exe_version_lbl.setFont(_ver_font)
        self._exe_version_lbl.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self._exe_version_lbl.setStyleSheet(
            f"QLineEdit{{background:{palette('bg_elevated')};color:{palette('text')};"
            f"border:1px solid {palette('border_hover')};border-radius:4px;"
            f"padding:1px 8px;font-size:{scaled(11, self)}px;font-weight:600;}}"
            f"QLineEdit:focus{{border-color:{palette('accent')};}}"
        )
        self._exe_version_lbl.setPlaceholderText(t('add_game.version_placeholder'))
        self._exe_version_lbl.setToolTip(t('add_game.exe_version_tooltip'))
        self._exe_version_lbl.textChanged.connect(self._fit_exe_version_width)
        self._exe_version_lbl.textEdited.connect(self._on_version_edited)
        self._exe_version_lbl.editingFinished.connect(self._on_version_edit_finished)
        exe_lbl_row = QHBoxLayout()
        exe_lbl_row.setContentsMargins(0, 0, 0, 0)
        exe_lbl_row.setSpacing(8)
        # Engine immediately to the RIGHT of the label — no stretch between.
        exe_lbl_row.addWidget(self._exe_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        exe_lbl_row.addWidget(self._engine_edit, 0, Qt.AlignmentFlag.AlignVCenter)
        exe_lbl_row.addWidget(self._exe_version_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        # The languages the game is offered in, filled by a web search. Hidden
        # while there are none; a click lists them with a bin on each, for the
        # ones a regional store offers and the user's own copy lacks.
        from ui.widgets.language_badge import LanguageBadge
        self._language_lbl = LanguageBadge()
        self._language_lbl.languages_changed.connect(self._on_languages_removed)
        exe_lbl_row.addWidget(self._language_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        exe_lbl_row.addStretch(1)
        exe_col.addLayout(exe_lbl_row)
        exe_row = QHBoxLayout()
        exe_row.setSpacing(6)
        self._exe_edit = QLineEdit()
        self._exe_edit.setPlaceholderText(
            "C:\\Games\\game.exe" if os.name == 'nt' else "/opt/games/game")
        self._exe_edit.setFixedHeight(_field_h)
        self._exe_edit.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._exe_edit.textChanged.connect(self._on_exe_changed)
        self._exe_edit.installEventFilter(self)   # keeps the ▾ centred on resize
        exe_row.addWidget(self._exe_edit, 1)
        # ▾ version picker: floats over the field's own bottom-center edge,
        # shown only once there's more than one exe path to choose among.
        # A contextual menu, nothing more to open afterward: clicking a
        # listed version there applies it as the primary immediately (see
        # _apply_exe_version_from_menu) — the field itself only ever
        # changes through an explicit action (this menu, or Browse/+),
        # never by merely picking something to look at.
        self._exe_version_btn = QPushButton("\u25be", self._exe_edit)
        self._exe_version_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        _ver_btn_side = scaled(18, self, min_px=16)
        self._exe_version_btn.setFixedSize(_ver_btn_side, _ver_btn_side)
        # A real round chip, not a bare glyph floating transparently on the
        # field \u2014 visible background/border at rest so it reads as an
        # obvious button sitting there, not something you'd only find by
        # accident. Deliberately NOT bg_elevated/border_hover (the version
        # badge's own pair) \u2014 both sit in the same near-black range as the
        # exe field behind it (#1a1a22 / #2a2a38), so paired together they
        # read as "quite black" with barely any definition. text_hint is
        # the first genuinely lighter tone in the palette, so it becomes
        # the FILL here instead \u2014 the reverse of its usual just-a-hint
        # role \u2014 with the arrow itself dark for contrast against that
        # now-lighter chip.
        self._exe_version_btn.setStyleSheet(
            f"QPushButton{{border:1px solid {palette('border_hover')};"
            f"border-radius:{_ver_btn_side // 2}px;background:{palette('text_hint')};"
            f"color:{palette('bg_card')};font-size:{scaled(9, self)}px;padding:0;}}"
            f"QPushButton:hover{{color:{palette('accent_text')};background:{palette('accent')};"
            f"border-color:{palette('accent')};}}"
        )
        self._exe_version_btn.setToolTip(t('add_game.exe_version_picker_tooltip'))
        self._exe_version_btn.clicked.connect(self._show_exe_version_menu)
        self._exe_version_btn.setVisible(False)
        # One button, not two: empty field → plain Browse; a path already
        # set → the add-version/overwrite menu (see _exe_plus_clicked). The
        # "+" only means something once there's something to branch on, so
        # a separate ever-present Browse button next to it was redundant.
        # Starts labeled as plain "Browse" — the field is always empty at
        # this exact point in construction, whether this becomes a brand
        # new game or an edit of an existing one (population runs later,
        # see _queue_initial_populate) — and _on_exe_changed keeps the
        # label/tooltip in step with the field from then on, so a fresh Add
        # Game never shows "+"/"track another version" before there is
        # anything to branch on.
        add_exe_btn = QPushButton(t("add_game.browse"))
        _add_exe_w = scaled(96, self, min_px=84)
        add_exe_btn.setFixedSize(_add_exe_w, _field_h)
        lock_min_size(add_exe_btn, _add_exe_w, _field_h,
                      policy_h=QSizePolicy.Policy.Fixed,
                      policy_v=QSizePolicy.Policy.Fixed)
        add_exe_btn.setToolTip(t('add_game.exe_browse_tooltip'))
        add_exe_btn.clicked.connect(self._exe_plus_clicked)
        self._exe_add_btn = add_exe_btn
        exe_row.addWidget(add_exe_btn)
        # No standalone trash button any more — deleting a version is a
        # per-row action INSIDE the ▾ menu now (see _show_exe_version_menu),
        # not a second control elsewhere the eye has to find separately.
        exe_col.addLayout(exe_row)
        right_col.addLayout(exe_col)
        self._refresh_exe_version_controls()
        self._update_exe_version_label()

        # Game ID (appid from launcher URL)
        appid_lbl = QLabel(t("add_game.game_id"))
        appid_lbl.setObjectName("form_field_lbl")
        appid_lbl.setFixedHeight(scaled(16, self, min_px=14))
        appid_row = QHBoxLayout()
        self._appid_edit = QLineEdit()
        self._appid_edit.setPlaceholderText(t('add_game.appid_placeholder'))
        self._appid_edit.setReadOnly(False)
        self._appid_edit.setFixedHeight(_field_h)
        self._appid_edit.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        appid_row.addWidget(self._appid_edit, 1)
        right_col.addWidget(appid_lbl)
        right_col.addLayout(appid_row)
        # Extra vertical space goes below the identity block, never into it.
        right_col.addStretch(1)

        top_row.addLayout(right_col, 1)
        layout.addLayout(top_row)
        yield

        # ── Developer · Year · Store URL (same row) ───────────────────────────
        meta_row = QHBoxLayout()
        meta_row.setSpacing(10)

        def _meta_col(label_key: str, placeholder_key: str):
            col = QVBoxLayout()
            col.setSpacing(3)
            lbl = QLabel(t(label_key))
            lbl.setObjectName("form_field_lbl")
            ed = QLineEdit()
            ed.setPlaceholderText(t(placeholder_key))
            ed.setStyleSheet(
                f"QLineEdit{{background:{palette('bg_input')};color:{palette('text')};"
                f"border:1px solid {palette('border')};border-radius:4px;padding:4px 6px;"
                f"font-size:{scaled(12, self)}px;}}"
            )
            col.addWidget(lbl)
            col.addWidget(ed)
            return col, ed

        dev_col,   self._developer_edit  = _meta_col("add_game.developer", "add_game.developer_placeholder")
        year_col,  self._year_edit       = _meta_col("add_game.year",      "add_game.year_placeholder")

        # Store URL column (label on top matching dev/year, url_row below)
        store_host = QFrame()
        store_host.setFrameShape(QFrame.Shape.NoFrame)
        store_col = QVBoxLayout(store_host)
        store_col.setContentsMargins(0, 0, 0, 0)
        store_col.setSpacing(3)
        store_lbl = QLabel(t("add_game.store_url"))
        store_lbl.setObjectName("form_field_lbl")
        store_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        store_col.addWidget(store_lbl)

        from ui.styles.arrow_icons import chevron_button_style as _url_chevron
        url_row = QHBoxLayout()
        url_row.setContentsMargins(0, 0, 0, 0)
        url_row.setSpacing(6)

        self._url_input = QLineEdit()
        self._url_input.setPlaceholderText(t("add_game.store_url_placeholder"))
        self._url_input.setFixedHeight(scaled(26, self, min_px=24))
        self._url_input.setMinimumWidth(scaled(130, self, min_px=100))
        self._url_input.setStyleSheet(
            f"QLineEdit{{background:{palette('bg_input')};border:1px solid {palette('border')};"
            f"border-radius:4px;padding:0 6px;font-size:{scaled(11, self)}px;color:{palette('text')};}}"
        )
        self._url_input.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._url_input.returnPressed.connect(self._add_url_from_input)

        _fetch = scaled(26, self, min_px=24)
        self._url_fetch_btn = QPushButton("🔗")
        self._url_fetch_btn.setObjectName("icon_btn")
        self._url_fetch_btn.setFixedSize(_fetch, _fetch)
        lock_min_size(self._url_fetch_btn, _fetch, _fetch,
                      policy_h=QSizePolicy.Policy.Fixed,
                      policy_v=QSizePolicy.Policy.Fixed)
        self._url_fetch_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._url_fetch_btn.setToolTip(t('add_game.fetch_from_url'))
        self._url_fetch_btn.clicked.connect(self._fetch_from_url_input)

        self._url_left_btn = QPushButton("")
        self._url_left_btn.setFixedSize(scaled(18, self, min_px=16), scaled(26, self))
        self._url_left_btn.setStyleSheet(_url_chevron("left"))
        self._url_left_btn.setVisible(False)
        self._url_left_btn.clicked.connect(self._scroll_urls_left)

        self._url_strip_frame = QFrame()
        self._url_strip_frame.setObjectName("url_strip")
        self._url_strip_frame.setFixedHeight(scaled(28, self))
        # A placeholder until there are chips to measure: the real width is
        # one chip, set in _rebuild_url_chips. Nothing is on screen until
        # then — the whole group is hidden while the list is empty.
        self._url_strip_frame.setFixedWidth(scaled(60, self, min_px=52))
        self._url_strip_frame.setVisible(False)
        _url_strip_lay = QHBoxLayout(self._url_strip_frame)
        _url_strip_lay.setContentsMargins(4, 1, 4, 1)
        _url_strip_lay.setSpacing(0)

        self._url_scroll = QScrollArea()
        self._url_scroll.setObjectName("strip_scroll")
        self._url_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._url_scroll.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._url_scroll.setWidgetResizable(True)
        _url_strip_lay.addWidget(self._url_scroll)

        self._url_container = QFrame()
        self._url_container.setObjectName("strip_host")
        self._url_chips_layout = QHBoxLayout(self._url_container)
        self._url_chips_layout.setContentsMargins(0, 2, 2, 2)
        self._url_chips_layout.setSpacing(4)
        self._url_chips_layout.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self._url_scroll.setWidget(self._url_container)
        self._url_scroll.horizontalScrollBar().rangeChanged.connect(
            lambda _mn, _mx: self._update_url_arrow_states())
        self._url_scroll.horizontalScrollBar().valueChanged.connect(
            lambda _v: self._update_url_arrow_states())

        self._url_right_btn = QPushButton("")
        self._url_right_btn.setFixedSize(scaled(18, self, min_px=16), scaled(26, self))
        self._url_right_btn.setStyleSheet(_url_chevron("right"))
        self._url_right_btn.setVisible(False)
        self._url_right_btn.clicked.connect(self._scroll_urls_right)

        self._url_chip_group = QFrame()
        self._url_chip_group.setVisible(False)
        _chip_group_lay = QHBoxLayout(self._url_chip_group)
        _chip_group_lay.setContentsMargins(0, 0, 0, 0)
        _chip_group_lay.setSpacing(2)
        _chip_group_lay.addWidget(self._url_left_btn)
        _chip_group_lay.addWidget(self._url_strip_frame)
        _chip_group_lay.addWidget(self._url_right_btn)

        url_row.addWidget(self._url_chip_group)
        url_row.addWidget(self._url_input, 1)
        url_row.addWidget(self._url_fetch_btn)

        store_col.addLayout(url_row)

        meta_row.addLayout(dev_col, 1)
        meta_row.addLayout(year_col, 1)
        meta_row.addWidget(store_host, 1)
        layout.addLayout(meta_row)



        self._store_urls: list[str] = []
        yield

        # ── Description + Category ────────────────────────────────────────────
        desc_cat_row = QHBoxLayout()
        desc_cat_row.setSpacing(12)

        # Description
        desc_col = QVBoxLayout()
        desc_col.setSpacing(4)
        desc_lbl = QLabel(t("library.description"))
        desc_lbl.setObjectName("form_field_lbl")
        self._desc_edit = QTextEdit()
        self._desc_edit.setPlaceholderText(t("library.description_placeholder"))
        self._desc_edit.setFixedHeight(scaled(60, self))
        self._desc_edit.setStyleSheet(
            f"QTextEdit{{background:{palette('bg_input')};color:{palette('text')};"
            f"border:1px solid {palette('border')};border-radius:4px;padding:4px;font-size:{scaled(12, self)}px;}}"
        )
        desc_col.addWidget(desc_lbl)
        desc_col.addWidget(self._desc_edit)
        desc_cat_row.addLayout(desc_col, 2)

        # Reviews and folder, in that order: the button sits level with the
        # description beside it, and the folder picker — which carries its own
        # label — reads better underneath than squeezed between the two.
        cat_col = QVBoxLayout()
        cat_col.setSpacing(4)

        # Reviews live in their own window: a rating, who wrote it and the
        # text of it need far more room than this form has, and there can be
        # any number of them. The button carries the count so the panel does
        # not have to be opened to find out there is nothing in it.
        self._reviews_btn = QPushButton()
        self._reviews_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._reviews_btn.setToolTip(t("reviews.button_tooltip"))
        self._reviews_btn.setFixedHeight(scaled(28, self, min_px=26))
        self._reviews_btn.setSizePolicy(
            QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        self._reviews_btn.setStyleSheet(
            f"QPushButton{{font-size:{scaled(11, self)}px;font-weight:600;padding:3px 10px;"
            f"background:{palette('bg_elevated')};color:{palette('text')};"
            f"border:1px solid {palette('border_hover')};border-radius:4px;}}"
            f"QPushButton:hover{{background:{palette('bg_button')};"
            f"border-color:{palette('accent')};color:{palette('accent')};}}"
        )
        self._reviews_btn.clicked.connect(self._open_reviews)
        cat_col.addWidget(self._reviews_btn)

        cat_lbl = QLabel(t("library.category"))
        cat_lbl.setObjectName("form_field_lbl")
        self._category_combo = QComboBox()
        self._category_combo.setMinimumWidth(scaled(140, self, min_px=120))
        self._category_combo.setSizePolicy(
            QSizePolicy.Policy.MinimumExpanding, QSizePolicy.Policy.Fixed)
        self._populate_category_combo()
        cat_col.addWidget(cat_lbl)
        cat_col.addWidget(self._category_combo)
        cat_col.addStretch()
        desc_cat_row.addLayout(cat_col, 1)

        layout.addLayout(desc_cat_row)

        # ── Tags ──────────────────────────────────────────────────────────────
        tag_lbl = QLabel(t("library.tags"))
        tag_lbl.setObjectName("form_field_lbl")
        layout.addWidget(tag_lbl)

        tag_widget = QWidget()
        tag_layout = QHBoxLayout(tag_widget)
        tag_layout.setContentsMargins(0, 0, 0, 0)
        tag_layout.setSpacing(2)

        # SVG chevrons from arrow_icons (same assets as theme scrollbars) —
        # Unicode ◀/▶ vanish on some Windows fonts / DPI scales.
        from ui.styles.arrow_icons import chevron_button_style
        self._tag_left_btn = QPushButton("")
        self._tag_left_btn.setFixedSize(scaled(24, self), scaled(28, self))
        self._tag_left_btn.setStyleSheet(chevron_button_style("left"))
        self._tag_left_btn.setVisible(False)
        self._tag_left_btn.clicked.connect(self._scroll_tags_left)

        # The strip CHROME (background + border) lives on a wrapper frame,
        # NOT on the scroll area: the wrapper's inner margins push the
        # scroll viewport — where chips get clipped — INWARD, so a cut tag
        # ends 10 px BEFORE the strip edge and its arrow, on visible strip
        # background, never flush under the button.
        self._tag_strip_frame = QFrame()
        self._tag_strip_frame.setObjectName("tag_strip")
        # FIXED strip: with the horizontal scrollbar AlwaysOff, a QScrollArea's
        # minimumSizeHint grows with the content, so overflowing/long chips
        # were widening the whole dialog (games with many long tags stretched
        # far beyond the others). A fixed viewport keeps the layout identical
        # for every game (~5 typical chips visible); the rest scrolls via the
        # arrow buttons.
        self._tag_strip_frame.setFixedHeight(scaled(32, self))
        self._tag_strip_frame.setFixedWidth(scaled(340, self))
        _strip_lay = QHBoxLayout(self._tag_strip_frame)
        _strip_lay.setContentsMargins(4, 1, 2, 1)
        _strip_lay.setSpacing(0)


        self._tag_scroll = QScrollArea()
        self._tag_scroll.setObjectName("strip_scroll")
        self._tag_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._tag_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        # setWidgetResizable(True) is REQUIRED so the inner container is always
        # at least as wide as the viewport and chips are visible.
        self._tag_scroll.setWidgetResizable(True)
        _strip_lay.addWidget(self._tag_scroll)

        # CONTINUOUS strip: the chips fill the whole width and the one
        # crossing the strip edge is simply clipped — no whole-chip
        # pagination (it left large empty gaps at the end of each page).
        # The contract is on the ARROWS instead: whenever any part of a
        # chip is beyond the edge, the arrow stays clickable and each
        # click scrolls further, snapping onto the clipped chip's start
        # (left) or its closing ✕ (right) so the walk never strands a
        # half-hidden tag. Arrow state follows the real scroll range.
        self._tag_scroll.horizontalScrollBar().rangeChanged.connect(
            lambda _mn, _mx: self._update_tag_arrow_states())
        self._tag_scroll.horizontalScrollBar().valueChanged.connect(
            lambda _v: self._update_tag_arrow_states())

        self._tag_container = QFrame()
        self._tag_container.setObjectName("strip_host")
        self._tag_chips_layout = QHBoxLayout(self._tag_container)
        self._tag_chips_layout.setContentsMargins(0, 3, 2, 3)
        self._tag_chips_layout.setSpacing(3)
        self._tag_chips_layout.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

        self._tag_scroll.setWidget(self._tag_container)

        self._tag_right_btn = QPushButton("")
        self._tag_right_btn.setFixedSize(scaled(24, self), scaled(28, self))
        self._tag_right_btn.setStyleSheet(chevron_button_style("right"))
        self._tag_right_btn.setVisible(False)
        self._tag_right_btn.clicked.connect(self._scroll_tags_right)

        tag_layout.addWidget(self._tag_left_btn)
        tag_layout.addWidget(self._tag_strip_frame)
        tag_layout.addWidget(self._tag_right_btn)

        self._tag_input = _GhostLineEdit()
        self._tag_input.setPlaceholderText(t("library.tags_placeholder"))
        self._tag_input.setStyleSheet(
            f"QLineEdit{{border:1px solid {palette('border')};background:{palette('bg_input')};"
            f"border-radius:4px;color:{palette('text')};font-size:{scaled(12, self)}px;padding:4px 8px;"
            f"min-width:120px;}}"
        )
        self._tag_input.returnPressed.connect(self._add_tag_from_input)
        # Registered-tag suggestions, backups-search style: typing opens a
        # popup list that refilters live; ↓/↑ move the highlight and mirror
        # it as a paint-only ghost (navigation NEVER adds anything by
        # itself). Confirming the highlight — Enter, a row click, or a
        # click on the painted ghost — COMPLETES THE TEXT with that tag
        # (no chip yet): the user can then type ", " and continue with the
        # next tag, or press Enter again to commit everything as chips.
        # Enter with no highlight commits the text as typed, so a new tag
        # that prefixes a registered one ("av" vs "Avventura") is always
        # enterable. The list starts with NO highlight (select_first=False).
        self._tag_suggest_matches: list[str] = []
        self._tag_suggest = _SuggestPopup(self)
        self._tag_suggest.item_activated.connect(self._on_tag_suggest_clicked)
        self._tag_input.textChanged.connect(self._update_tag_suggest)
        self._tag_input.ghost_accepted.connect(
            lambda: self._complete_tag_text(self._tag_suggest_current()))
        self._tag_input.installEventFilter(self)

        # The strip is fixed-width: any extra row width goes to the input.
        tag_row = QHBoxLayout()
        tag_row.addWidget(tag_widget)
        tag_row.addWidget(self._tag_input, 1)
        self._tags: list[str] = []
        self._languages: list[str] = []

        layout.addLayout(tag_row)

        sep2 = QFrame(); sep2.setFrameShape(QFrame.Shape.HLine)
        layout.addWidget(sep2)
        yield

        # ── Save paths ────────────────────────────────────────────────────────
        # Label left, compact Detect / Extended scan on the right (same row).
        paths_hdr = QHBoxLayout()
        paths_hdr.setSpacing(8)
        paths_lbl = QLabel(t("add_game.save_path"))
        paths_lbl.setObjectName("form_field_lbl")
        paths_hdr.addWidget(paths_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        paths_hdr.addStretch(1)

        self._detect_btn = QPushButton(t("add_game.detect"))
        _dh = scaled(26, self, min_px=24)
        lock_min_size(
            self._detect_btn, scaled(64, self, min_px=56), _dh,
            policy_h=QSizePolicy.Policy.Fixed,
            policy_v=QSizePolicy.Policy.Fixed)
        self._detect_btn.setFixedHeight(_dh)
        self._detect_btn.setStyleSheet(
            f"QPushButton{{border:1px solid {palette('border')};background:{palette('bg_elevated')};"
            f"color:{palette('text')};border-radius:4px;font-size:{scaled(11, self)}px;padding:0 8px;}}"
            f"QPushButton:hover{{background:{palette('bg_card')};border-color:{palette('accent')};}}"
        )
        self._detect_btn.clicked.connect(self._start_detect)

        self._extended_scan_btn = QPushButton(t("auto_scan.extended_scan_btn"))
        lock_min_size(
            self._extended_scan_btn, scaled(96, self, min_px=84), _dh,
            policy_h=QSizePolicy.Policy.Fixed,
            policy_v=QSizePolicy.Policy.Fixed)
        self._extended_scan_btn.setFixedHeight(_dh)
        self._extended_scan_btn.setToolTip(t("auto_scan.general_scan_hint"))
        self._extended_scan_btn.setEnabled(False)
        self._extended_scan_btn.clicked.connect(self._start_extended_detect)
        self._extended_scan_btn.setStyleSheet(
            f"QPushButton{{border:1px solid {palette('border')};background:{palette('bg_elevated')};"
            f"color:{palette('text_muted')};border-radius:4px;font-size:{scaled(11, self)}px;padding:0 8px;}}"
            f"QPushButton:enabled{{color:{palette('text')};border-color:{palette('accent')};}}"
            f"QPushButton:hover:enabled{{background:{palette('bg_card')};}}"
        )
        paths_hdr.addWidget(self._detect_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        paths_hdr.addWidget(self._extended_scan_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(paths_hdr)

        # Path list: only vertical scroll when many rows; keep floor small so
        # the dialog fits without a body scrollbar on normal heights.
        self._PATHS_FLOOR = 120
        self._PATHS_MIN_H = self._PATHS_FLOOR
        self._paths_scroll = QScrollArea()
        self._paths_scroll.setWidgetResizable(True)
        self._paths_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._paths_scroll.setMinimumHeight(self._PATHS_MIN_H)
        # Preferred height = content floor; stretch still absorbs extra dialog
        # height when the user enlarges the window.
        self._paths_scroll.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self._paths_container = QWidget()
        self._paths_container.setObjectName("transparent_bg")
        self._paths_layout = QVBoxLayout(self._paths_container)
        self._paths_layout.setContentsMargins(0, 0, 0, 0)
        self._paths_layout.setSpacing(4)
        # Section: "Your paths" (always above detected)
        self._manual_section_lbl, manual_hdr_row = self._build_path_section_header(
            t('add_game.your_save_folders'), "manual", "form_section_lbl")
        self._paths_layout.addWidget(manual_hdr_row)
        self._paths_empty_lbl = QLabel(t('add_game.no_paths_added'))
        self._paths_empty_lbl.setObjectName("form_empty_lbl")
        self._paths_empty_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._paths_layout.addWidget(self._paths_empty_lbl)
        # Separator and "Detected" section header — hidden until detection runs
        self._detected_sep = QFrame(); self._detected_sep.setFrameShape(QFrame.Shape.HLine)
        self._detected_sep.setVisible(False)
        self._detected_section_lbl, detected_hdr_row = self._build_path_section_header(
            t('add_game.auto_detected'), "detected", "form_section_lbl_faint")
        detected_hdr_row.setVisible(False)
        self._detected_hdr_row = detected_hdr_row
        self._paths_layout.addWidget(self._detected_sep)
        self._paths_layout.addWidget(detected_hdr_row)
        # The second copy of the same saves (Ren'Py writes them twice): under its own heading, unticked.
        self._dup_section_lbl, dup_hdr_row = self._build_path_section_header(
            t('auto_scan.duplicate_header'), "duplicate", "form_section_lbl_faint")
        self._dup_section_lbl.setToolTip(t('auto_scan.duplicate_tip'))
        dup_hdr_row.setVisible(False)
        self._dup_hdr_row = dup_hdr_row
        self._paths_layout.addWidget(dup_hdr_row)
        self._paths_layout.addStretch()
        self._paths_scroll.setWidget(self._paths_container)
        layout.addWidget(self._paths_scroll, 1)
        mediate_panel_scroll(
            self._paths_scroll, getattr(self, "_panel_size", None),
            list_content=True)

        # Manual add row
        manual_row = QHBoxLayout()
        self._manual_path = QLineEdit()
        self._manual_path.setPlaceholderText(t('add_game.manual_path_placeholder'))
        self._manual_path.setMinimumWidth(scaled(160, self, min_px=120))
        add_path_btn = QPushButton("+")
        _add_w = scaled(36, self, min_px=32)
        add_path_btn.setFixedWidth(_add_w)
        lock_min_size(add_path_btn, _add_w, scaled(28, self, min_px=26),
                      policy_h=QSizePolicy.Policy.Fixed,
                      policy_v=QSizePolicy.Policy.Fixed)
        add_path_btn.setToolTip(t('add_game.add_path_manually'))
        add_path_btn.clicked.connect(self._add_manual_path)
        browse_save = QPushButton(t("add_game.browse"))
        _br_w = scaled(80, self, min_px=72)
        browse_save.setFixedWidth(_br_w)
        lock_min_size(browse_save, _br_w, scaled(28, self, min_px=26),
                      policy_h=QSizePolicy.Policy.Fixed,
                      policy_v=QSizePolicy.Policy.Fixed)
        browse_save.clicked.connect(self._browse_save)
        manual_row.addWidget(self._manual_path, 1)
        manual_row.addWidget(add_path_btn)
        manual_row.addWidget(browse_save)
        layout.addLayout(manual_row)

        # ── Ignored paths — right below the manual path row ──────────────────
        # Paths deleted here or in a post-game-exit save confirmation are
        # excluded from future scans permanently — this is the way back from
        # an accidental delete.
        # Present when ADDING a game too: a ✕ there is just as permanent
        # (it's recorded against the entry's id the moment it's created), so
        # it needs the same way back. Edit mode shows the box always — it can
        # hold entries from earlier sessions; add mode has nothing stored yet,
        # so the box appears as soon as the first row is deleted.
        self._ignored_paths_box = QWidget()
        _ig_vbox = QVBoxLayout(self._ignored_paths_box)
        _ig_vbox.setContentsMargins(0, 0, 0, 0)
        _ig_vbox.setSpacing(2)

        ignored_lbl = QLabel(t("add_game.ignored_paths_section"))
        ignored_lbl.setObjectName("form_field_lbl")
        _ig_vbox.addWidget(ignored_lbl)

        ignored_row = QHBoxLayout()
        self._ignored_paths_count_lbl = QLabel()
        self._ignored_paths_count_lbl.setObjectName("form_muted_sm")
        manage_ignored_btn = QPushButton(t("add_game.manage_ignored_paths_btn"))
        lock_min_size(
            manage_ignored_btn, scaled(88, self, min_px=72), scaled(28, self, min_px=26),
            policy_h=QSizePolicy.Policy.Minimum,
            policy_v=QSizePolicy.Policy.Fixed)
        manage_ignored_btn.clicked.connect(self._open_ignored_paths_dialog)
        ignored_row.addWidget(self._ignored_paths_count_lbl, 1)
        ignored_row.addWidget(manage_ignored_btn)
        _ig_vbox.addLayout(ignored_row)

        layout.addWidget(self._ignored_paths_box)
        self._ignored_paths_box.setVisible(bool(self._editing_entry))
        self._refresh_ignored_paths_count()

        self._status_lbl = QLabel()
        fs = scaled(12, self)
        self._status_lbl.setStyleSheet(f"color:{palette('accent')};font-size:{fs}px;")
        self._search_progress = QProgressBar()
        self._search_progress.setRange(0, 0)
        self._search_progress.setFixedHeight(scaled(4, self))
        self._search_progress.setFixedWidth(scaled(120, self))
        self._search_progress.setVisible(False)
        status_row = QHBoxLayout()
        status_row.addWidget(self._status_lbl, 1)
        status_row.addWidget(self._search_progress)
        layout.addLayout(status_row)
        self._status_row = status_row       # (the "Verify manually" offer goes beside the status: search_flow)
        yield

        sep3 = QFrame(); sep3.setFrameShape(QFrame.Shape.HLine)
        layout.addWidget(sep3)

        # ── Backup settings ───────────────────────────────────────────────────
        backup_header = QHBoxLayout()
        backup_lbl = QLabel(t("add_game.backup_settings"))
        backup_lbl.setObjectName("form_field_lbl")
        backup_header.addWidget(backup_lbl)
        layout.addLayout(backup_header)

        # Auto backup switch
        switch_row = QHBoxLayout()
        self._auto_backup_cb = QCheckBox(t("add_game.auto_backup_enabled"))
        self._auto_backup_cb.setChecked(True)  # Default enabled
        self._auto_backup_cb.setObjectName("form_secondary_lbl")
        switch_row.addWidget(self._auto_backup_cb)
        switch_row.addStretch()
        layout.addLayout(switch_row)

        backup_row = QHBoxLayout()
        self._backup_interval_spin = QSpinBox()
        self._backup_interval_spin.setRange(1, 120)
        self._backup_interval_spin.setSuffix(" min")
        self._backup_interval_spin.setValue(10)  # Default 10 minutes
        self._backup_interval_spin.setToolTip(t("add_game.backup_interval_tooltip"))
        backup_interval_lbl = QLabel(t("add_game.backup_interval_tooltip"))
        backup_interval_lbl.setObjectName("form_muted_sm")
        backup_row.addWidget(backup_interval_lbl)
        backup_row.addWidget(self._backup_interval_spin)
        backup_row.addStretch()
        layout.addLayout(backup_row)

        # Bottom buttons
        btn_row = QHBoxLayout()
        btn_row.addStretch()
        cancel_btn = QPushButton(t("add_game.cancel"))
        cancel_btn.clicked.connect(self.reject)
        self._add_btn = QPushButton(t("common.save") if self._editing_entry else t("add_game.add"))
        self._add_btn.setObjectName("primary_btn")
        self._add_btn.setEnabled(False)  # until populate finishes
        self._add_btn.clicked.connect(self._add_game)
        btn_row.addWidget(cancel_btn)
        btn_row.addWidget(self._add_btn)
        # Footer always reachable under the form (no outer body scroll).
        self._root_layout.addLayout(btn_row)
        # Last section — StopIteration ends the async pump.

    def _pending_removed_paths(self) -> list[str]:
        """This session's trashed rows that are still gone from the list —
        a path deleted and then re-added (manually, re-detected or restored)
        must NOT be ignored."""
        return [p for p in self._removed_paths if p not in self._save_paths]

    def _refresh_ignored_paths_count(self):
        """Update the 'N paths excluded from future scans' label."""
        if not hasattr(self, '_ignored_paths_count_lbl'):
            return
        from core.config_manager import get_config
        # No id before the entry exists — a new game can only have this
        # session's deletions, never a stored list.
        gid = self._editing_entry.id if self._editing_entry else ""
        stored = get_config().get("auto_scan_deleted_paths", {}).get(gid, []) if gid else []
        # Session deletions count too: they're already gone from the list, so
        # the label would otherwise under-report until Save.
        n = len(set(stored) | set(self._pending_removed_paths()))
        if n:
            self._ignored_paths_count_lbl.setText(t("add_game.ignored_paths_count", count=n))
        else:
            self._ignored_paths_count_lbl.setText(t("add_game.ignored_paths_none"))
        if not self._editing_entry and hasattr(self, '_ignored_paths_box'):
            self._ignored_paths_box.setVisible(n > 0)

    def _owning_path_row(self, candidate: str):
        """The PathRow whose save path CONTAINS *candidate*, if any.

        That is what tells a restored file from a restored folder: a file
        lives under a path already in the list, a path does not.
        """
        from core import is_relative_to
        best, best_len = None, -1
        for i in range(self._paths_layout.count()):
            item = self._paths_layout.itemAt(i)
            w = item.widget() if item else None
            if not isinstance(w, PathRow):
                continue
            base = w.get_path()
            if not base or base == candidate:
                continue
            try:
                if is_relative_to(Path(candidate), Path(base)) and len(base) > best_len:
                    best, best_len = w, len(base)
            except (OSError, ValueError):
                continue
        return best

    def _open_ignored_paths_dialog(self):
        gid = self._editing_entry.id if self._editing_entry else ""
        gname = (self._editing_entry.name if self._editing_entry
                 else self._name_edit.text().strip())
        dlg = IgnoredPathsDialog(gid, gname, parent=self,
                                 extra_paths=self._pending_removed_paths())
        if dlg.exec() == QDialog.DialogCode.Accepted:
            # Restoring means "I want this path back" — so besides removing
            # it from the ignored store, insert it STRAIGHT into the
            # dialog's save-path list as a user path (saved with the entry
            # on confirm), instead of waiting for a future scan to
            # re-propose it.
            touched_rows = set()
            for p in getattr(dlg, "restored_paths", []) or []:
                # Undo a not-yet-persisted deletion from this same session.
                if p in self._removed_paths:
                    self._removed_paths.remove(p)
                # A binned FILE belongs back in the list it was binned from,
                # not beside it. Adding it as a save path of its own made a
                # second entry for something that already had one — the file
                # would show up as a path next to the folder that contains
                # it, and the folder's own list still would not have it back.
                owner = self._owning_path_row(p)
                if owner is not None:
                    owner.refresh_files()
                    touched_rows.add(owner)
                    continue
                self._add_path(p)
            for row in touched_rows:
                row.set_checked(True)     # a path with a restored file is in
            self._refresh_ignored_paths_count()

    # ── Image management ──────────────────────────────────────────────────────

    def _show_image_modal(self):
        """Full-size image viewer modal.

        Features:
        - Semi-transparent dark backdrop; clicking outside the rendered image
          (not merely outside the label) closes the viewer
        - ✕ button top-right with visible label
        - ⛶ fullscreen toggle anchored to the image's top-right corner; in
          fullscreen every control fades out while the mouse is idle so the
          image can be viewed without distractions (move the mouse to bring
          the controls back, Esc leaves fullscreen first, then closes). They
          stay while the pointer rests on a button or the thumbnails.
        - Prev / Next navigation buttons and ←/→ keys
        - Thumbnail strip at the bottom (between the nav arrows) with active highlight
        """
        if not self._detected_images:
            return
        from PySide6.QtWidgets import (
            QDialog, QLabel, QPushButton, QHBoxLayout, QVBoxLayout, QScrollArea
        )
        from PySide6.QtGui import QPixmap
        from PySide6.QtCore import Qt, QEvent, QObject, QRect

        dlg = QDialog(self)
        dlg.setWindowTitle(t('add_game.image_viewer_title'))
        dlg.setModal(True)
        dlg.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Dialog)
        dlg.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        dlg.setProperty("xs_designed_translucent", True)      # (its rounded corners are drawn by its own widgets: see ui.exclusive_session)
        dlg.setStyleSheet("QDialog{background:transparent;}")

        outer = QWidget(dlg)
        br = scaled(12, dlg)
        outer.setStyleSheet(f"background:rgba(0,0,0,0.85);border-radius:{br}px;")
        outer_layout = QVBoxLayout(dlg)
        outer_layout.setContentsMargins(0, 0, 0, 0)
        outer_layout.addWidget(outer)

        dlg.resize(self.width(), self.height())
        dlg.move(self.mapToGlobal(self.rect().topLeft()))

        v = QVBoxLayout(outer)
        v.setContentsMargins(24, 14, 24, 16)
        v.setSpacing(8)

        _fs = {"on": False}   # fullscreen state (closure-mutable)

        # ── Main image ────────────────────────────────────────────────────────
        # Only the image lives in the layout; every control (close button,
        # nav/thumbnail bar, ⛶) FLOATS on top of it. Hiding the controls in
        # fullscreen therefore never re-layouts, so the image doesn't resize.
        self._modal_idx = self._current_image_idx
        img_lbl = QLabel()
        img_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        img_lbl.setMinimumSize(scaled(400, self), scaled(240, self))
        img_lbl.setObjectName("transparent_bg")
        v.addWidget(img_lbl, 1)

        # ── Top bar: ⛶ fullscreen toggle (left) + ✕ close (right) ──────────
        top_bar = QWidget(outer)
        top_bar.setObjectName("transparent_bg")
        top_row = QHBoxLayout(top_bar)
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(8)

        # ⛶ fullscreen toggle — placed in the top bar (left side) so tall/
        # portrait images can never obscure it. Previously anchored to the
        # image's top-right pixel corner, which for portrait images sits
        # mid-screen and was hidden behind the image content.
        fs_btn = QPushButton("⛶")
        fs_btn.setFixedSize(scaled(32, dlg), scaled(28, dlg))
        fs_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        fs_btn.setToolTip(t('add_game.fullscreen_enter'))
        fs_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        fs_btn.setStyleSheet(
            f"QPushButton{{background:rgba(0,0,0,0.55);color:rgba(255,255,255,0.85);"
            f"border:1px solid rgba(255,255,255,0.25);border-radius:6px;"
            f"font-size:{scaled(16, dlg)}px;padding:0;}}"
            f"QPushButton:hover{{background:rgba(255,255,255,0.2);color:#fff;}}"
        )
        top_row.addWidget(fs_btn)

        top_row.addStretch()

        close_btn = QPushButton(t('add_game.close_modal'))
        close_btn.setFixedHeight(scaled(28, dlg))
        close_btn.setStyleSheet(
            f"QPushButton{{background:rgba(0,0,0,0.55);color:#fff;border:none;"
            f"border-radius:5px;font-size:{scaled(12, dlg)}px;font-weight:700;padding:0 14px;}}"
            f"QPushButton:hover{{background:#c0392b;color:#fff;}}"
        )
        close_btn.clicked.connect(dlg.accept)
        close_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        top_row.addWidget(close_btn)

        def _pixmap_rect_in_label() -> QRect:
            """Rect of the rendered pixmap inside img_lbl (label coords)."""
            pm = img_lbl.pixmap()
            if pm is None or pm.isNull():
                return QRect(0, 0, img_lbl.width(), img_lbl.height())
            dpr = pm.devicePixelRatio() or 1.0
            pw, ph = int(pm.width() / dpr), int(pm.height() / dpr)
            return QRect((img_lbl.width() - pw) // 2,
                         (img_lbl.height() - ph) // 2, pw, ph)

        def _position_fs_btn():
            # fs_btn is now in the top bar (not anchored to the image),
            # so no repositioning is needed. Kept as no-op because
            # _fit_to_label() and resizeEvent callers reference it.
            fs_btn.raise_()

        # thumbnail strip + nav (built after img_lbl so _update_thumbs can reference them)
        thumb_labels: list[QLabel] = []

        # Source pixmap for the current image, kept unscaled so the view can
        # be re-fitted to whatever space it actually gets. Both this and the
        # dialog itself are reachable from self so _shelve() can release them
        # while the exec() loop is still running.
        _src: dict = {"px": None, "fitted": None}
        self._modal_src = _src
        self._modal_viewer_dlg = dlg

        def _fit_to_label():
            """Scale the source to the LABEL's real size.

            Deriving the size from dlg.width()/height() was the bug: on open,
            and on entering or leaving fullscreen, the window manager grants
            the new geometry asynchronously, so those numbers were still the
            previous ones when the image was scaled — the picture came up at
            the wrong size and only snapped into place if something later
            happened to reload it. The label's own resize event IS the moment
            the available space is known, so that is what drives this.
            """
            px = _src["px"]
            if px is None or px.isNull():
                return
            avail = img_lbl.size()
            if avail.width() < 40 or avail.height() < 40:
                return
            # Scaled to REAL pixels, not to Qt's. On a display that magnifies
            # everything, fitting to Qt's coordinates throws away the detail
            # that magnification then has to invent back — which showed as a
            # soft, blocky picture in the window and not at full screen,
            # where almost nothing had been thrown away to begin with.
            dpr = display_scale()
            if _src["fitted"] == (avail.width(), avail.height(), dpr):
                return                      # already fitted to this size
            _src["fitted"] = (avail.width(), avail.height(), dpr)
            shown = px.scaled(int(round(avail.width() * dpr)),
                              int(round(avail.height() * dpr)),
                              Qt.AspectRatioMode.KeepAspectRatio,
                              Qt.TransformationMode.SmoothTransformation)
            shown.setDevicePixelRatio(dpr)
            img_lbl.setPixmap(shown)
            _position_fs_btn()

        def _load_modal_img():
            if 0 <= self._modal_idx < len(self._detected_images):
                # Through the cache: this runs on every arrow AND on every
                # fullscreen toggle, and decoding a large picture again is
                # the whole of the pause that used to come with both.
                px = viewer_pixmap(self._detected_images[self._modal_idx])
                _src["px"] = None if px.isNull() else px
                _src["fitted"] = None
                _fit_to_label()
            _update_thumbs()
            prev_btn.setEnabled(self._modal_idx > 0)
            next_btn.setEnabled(self._modal_idx < len(self._detected_images) - 1)
            _position_fs_btn()

        def _update_thumbs():
            for i, lbl in enumerate(thumb_labels):
                active = (i == self._modal_idx)
                lbl.setStyleSheet(
                    f"border:2px solid {'#fff' if active else 'rgba(255,255,255,0.25)'};"
                    f"border-radius:3px;background:{'rgba(255,255,255,0.15)' if active else 'transparent'};"
                    f"opacity:{'1' if active else '0.6'};"
                )
            # Every way of changing the picture ends here (◀ ▶, ←/→, a click on a
            # miniature, the first load): the strip follows the selection.
            _reveal_thumb()
            # Once more when the strip has its real size: on the first load, and when
            # the window and its layout have not caught up with what was just done.
            QTimer.singleShot(0, _reveal_thumb)

        def _reveal_thumb():
            """Scroll the strip so the active miniature is in view, in the middle of it
            when the strip is longer than the room it has (the bar clamps the value, and a
            strip that fits has nothing to scroll). With many pictures and little room -
            the windowed viewer - an active miniature left where it was is cut off or
            out of sight altogether."""
            if not 0 <= self._modal_idx < len(thumb_labels):
                return
            lbl = thumb_labels[self._modal_idx]
            bar = thumb_scroll.horizontalScrollBar()
            bar.setValue(lbl.x() + lbl.width() // 2 - thumb_scroll.viewport().width() // 2)

        # ── Nav row with thumbnail strip in the middle ────────────────────────
        # Floats over the bottom edge of the image (not a layout row) with a
        # translucent backdrop so hiding it never re-layouts the image.
        nav_bar = QWidget(outer)
        nav_bar.setObjectName("modal_nav_bar")
        nav_bar.setStyleSheet(
            "QWidget#modal_nav_bar{background:rgba(0,0,0,0.45);border-radius:8px;}"
        )
        nav_row = QHBoxLayout(nav_bar)
        nav_row.setContentsMargins(8, 4, 8, 4)
        nav_row.setSpacing(8)

        _btn_style = (
            f"QPushButton{{background:{palette('accent')};color:{palette('accent_text')};"
            f"border:none;border-radius:5px;padding:6px 14px;font-size:{scaled(13, dlg)}px;font-weight:700;}}"
            f"QPushButton:hover{{background:{palette('accent_hover')};}}"
            "QPushButton:disabled{background:rgba(255,255,255,0.08);color:rgba(255,255,255,0.25);}"
        )
        prev_btn = QPushButton(f"◀  {t('add_game.previous_image')}")
        prev_btn.setFixedHeight(scaled(36, dlg))
        prev_btn.setStyleSheet(_btn_style)
        prev_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        next_btn = QPushButton(f"{t('add_game.next_image')}  ▶")
        next_btn.setFixedHeight(scaled(36, dlg))
        next_btn.setStyleSheet(_btn_style)
        next_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        # Thumbnail strip
        thumb_scroll = QScrollArea()
        thumb_scroll.setFixedHeight(scaled(52, dlg))
        thumb_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        thumb_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        thumb_scroll.setFrameShape(thumb_scroll.Shape.NoFrame)
        thumb_scroll.setStyleSheet("background:transparent;border:none;")
        thumb_container = QWidget()
        thumb_container.setObjectName("transparent_bg")
        thumb_row = QHBoxLayout(thumb_container)
        thumb_row.setContentsMargins(4, 2, 4, 2)
        thumb_row.setSpacing(6)
        thumb_row.setAlignment(Qt.AlignmentFlag.AlignHCenter)

        for i, img_path in enumerate(self._detected_images):
            lbl = QLabel()
            lbl.setFixedSize(scaled(60, dlg), scaled(40, dlg))
            lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            bw = scaled(2, dlg)
            br = scaled(3, dlg)
            lbl.setStyleSheet(f"border:{bw}px solid rgba(255,255,255,0.25);border-radius:{br}px;")
            lbl.setCursor(Qt.CursorShape.PointingHandCursor)
            # Capture index for click
            def _make_click(idx):
                def _click(event):
                    self._modal_idx = idx
                    _load_modal_img()
                return _click
            lbl.mousePressEvent = _make_click(i)
            thumb_labels.append(lbl)
            thumb_row.addWidget(lbl)

        def _fill_thumbs(i: int = 0):
            """Draw the strip one picture at a time, after the viewer is up.

            Decoding them all before showing anything is what kept the viewer
            waiting on a folder of large images — and the picture the player
            actually asked for was behind all of it. The frames are laid out
            immediately, at their real size so nothing moves, and each fills
            in as it is read. They are cached, so this is only ever paid once.
            """
            if i >= len(thumb_labels):
                return
            try:
                px_t = thumbnail_pixmap(self._detected_images[i], 60, 40)
                if not px_t.isNull():
                    thumb_labels[i].setPixmap(px_t)
            except Exception as e:
                logger.debug(f"Thumbnail {i} failed: {e}")
            QTimer.singleShot(0, lambda: _fill_thumbs(i + 1))

        QTimer.singleShot(0, _fill_thumbs)

        thumb_scroll.setWidget(thumb_container)
        thumb_container.adjustSize()
        thumb_scroll.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)
        # QScrollArea defaults to StrongFocus and uses ←/→ itself to scroll
        # its content once focused (e.g. after clicking a thumbnail) — that
        # silently swallows the arrow keys before they ever reach the
        # dialog's own keyPressEvent below. This viewer has no need for
        # keyboard focus on the strip itself, so keyboard nav should always
        # go to the image, never to scrolling the thumbnails.
        thumb_scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        def _go_prev():
            if self._modal_idx > 0:
                self._modal_idx -= 1
                _load_modal_img()

        def _go_next():
            if self._modal_idx < len(self._detected_images) - 1:
                self._modal_idx += 1
                _load_modal_img()

        prev_btn.clicked.connect(_go_prev)
        next_btn.clicked.connect(_go_next)

        nav_row.addWidget(prev_btn)
        nav_row.addWidget(thumb_scroll, 1)
        nav_row.addWidget(next_btn)

        # ── Floating-chrome placement (top bar + nav bar over the image) ─────
        def _layout_chrome():
            m = 14
            top_bar.setGeometry(m, m, max(outer.width() - 2 * m, 50),
                                close_btn.height())
            nh = nav_bar.sizeHint().height()
            nav_bar.setGeometry(m, max(outer.height() - nh - m, 0),
                                max(outer.width() - 2 * m, 50), nh)
            top_bar.raise_()
            nav_bar.raise_()
            fs_btn.raise_()

        # ── Fullscreen: toggle + idle auto-hide of every control ─────────────
        hide_timer = QTimer(dlg)
        hide_timer.setSingleShot(True)
        hide_timer.setInterval(1500)

        def _set_chrome_visible(visible: bool):
            # Controls are overlays on the image: toggling them never
            # re-layouts, so the image keeps its exact size and position.
            top_bar.setVisible(visible)
            nav_bar.setVisible(visible)
            fs_btn.setVisible(visible)
            if visible:
                dlg.unsetCursor()
                _layout_chrome()
            else:
                dlg.setCursor(Qt.CursorShape.BlankCursor)

        def _pointer_on_control() -> bool:
            """Whether the pointer is resting on a button or on the thumbnails.

            Asked when the idle timer fires rather than tracked from mouse
            moves: the buttons and thumbnails are children with no mouse
            tracking, so moves over them never reach the move filter below.
            Empty space in the top or bottom bar does not count — only
            something there is to press.
            """
            from PySide6.QtGui import QCursor
            pos = QCursor.pos()
            for w in (fs_btn, close_btn, prev_btn, next_btn, thumb_scroll):
                if w.isVisible() and w.rect().contains(w.mapFromGlobal(pos)):
                    return True
            return False

        def _on_idle():
            if not _fs["on"]:
                return
            if _pointer_on_control():
                # Someone is using the controls: leave them, look again later.
                hide_timer.start()
                return
            _set_chrome_visible(False)

        hide_timer.timeout.connect(_on_idle)

        def _wake_chrome():
            """Mouse activity: show controls; re-arm the idle timer in fullscreen."""
            if _fs["on"]:
                if not nav_bar.isVisible():
                    _set_chrome_visible(True)
                hide_timer.start()

        def _toggle_fs():
            """Cover the screen via setGeometry — never showFullScreen().

            showFullScreen() animates a resize from the window centre on
            Windows; jumping geometry while opacity is 0 avoids that.
            """
            from PySide6.QtWidgets import QApplication
            from PySide6.QtCore import QEventLoop

            entering = not _fs["on"]
            _fs["on"] = entering
            dlg.setWindowOpacity(0.0)
            # Let the compositor actually APPLY the transparency before the
            # window moves. setWindowOpacity only asks; on Windows the change
            # goes through DWM and does not take effect until the event loop
            # turns. Without this the geometry jump below happened while the
            # window was still fully painted, so the whole point of going
            # transparent was lost and the resize was visible — growing out
            # from the anchored edge, which is exactly what it looks like.
            QApplication.processEvents(
                QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
            dlg.setUpdatesEnabled(False)
            try:
                if entering:
                    _fs["restore_geo"] = QRect(dlg.geometry())
                    screen = dlg.screen() or QApplication.primaryScreen()
                    if screen is not None:
                        dlg.setGeometry(screen.geometry())
                    fs_btn.setText("🗗")
                    fs_btn.setToolTip(t('add_game.fullscreen_exit'))
                    outer.setStyleSheet(
                        "background:rgba(0,0,0,0.97);border-radius:0px;")
                else:
                    hide_timer.stop()
                    fs_btn.setText("⛶")
                    fs_btn.setToolTip(t('add_game.fullscreen_enter'))
                    outer.setStyleSheet(
                        "background:rgba(0,0,0,0.85);border-radius:12px;")
                    _set_chrome_visible(True)
                    geo = _fs.get("restore_geo")
                    if geo is not None and geo.isValid():
                        dlg.setGeometry(geo)
                    else:
                        dlg.resize(self.width(), self.height())
                        dlg.move(self.mapToGlobal(self.rect().topLeft()))
                _src["fitted"] = None
                # Let the layout settle to the NEW geometry BEFORE repainting:
                # a single processEvents may leave the label at the old size
                # for one frame, which is the visible resize flicker.
                _prev = None
                for _i in range(12):
                    QApplication.processEvents(
                        QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
                    _cur = (img_lbl.width(), img_lbl.height())
                    if _cur == _prev:
                        break
                    _prev = _cur
                _fit_to_label()
                _layout_chrome()
                _position_fs_btn()
            finally:
                dlg.setUpdatesEnabled(True)
                dlg.setWindowOpacity(1.0)
            if entering:
                hide_timer.start()

        fs_btn.clicked.connect(_toggle_fs)

        # Wake the controls on any mouse move over the viewer (children too)
        class _MoveWatch(QObject):
            def eventFilter(self, obj, ev):
                if ev.type() == QEvent.Type.MouseMove:
                    _wake_chrome()
                elif ev.type() == QEvent.Type.Resize:
                    if obj is img_lbl:
                        if not _fs.get("on") or dlg.windowOpacity() > 0.5:
                            _fit_to_label()
                            _position_fs_btn()
                    elif obj is outer:
                        _layout_chrome()
                    elif obj is thumb_scroll.viewport():
                        _reveal_thumb()         # (fullscreen on/off, the window resized)
                return False

        _watch = _MoveWatch(dlg)
        for _w in (dlg, outer, img_lbl):
            _w.setMouseTracking(True)
            _w.installEventFilter(_watch)
        thumb_scroll.viewport().installEventFilter(_watch)

        # Esc leaves fullscreen first (then the default reject closes);
        # ←/→ navigate between images.
        _orig_key = dlg.keyPressEvent

        def _key(ev):
            if ev.key() == Qt.Key.Key_Escape and _fs["on"]:
                _toggle_fs()
                return
            if ev.key() == Qt.Key.Key_Left:
                _go_prev()
                return
            if ev.key() == Qt.Key.Key_Right:
                _go_next()
                return
            _orig_key(ev)

        dlg.keyPressEvent = _key

        _load_modal_img()
        _layout_chrome()
        dlg.setFocus(Qt.FocusReason.OtherFocusReason)

        # Click on the dark area OUTSIDE the rendered image closes the viewer
        # (windowed mode only — QLabel ignores presses, so clicks anywhere on
        # the label propagate here; hit-test the actual pixmap, not the whole
        # stretched label, or the empty bands beside the image feel dead).
        def _backdrop_press(event):
            if _fs["on"]:
                _wake_chrome()
                return
            pt = event.position().toPoint()
            px_rect = _pixmap_rect_in_label().translated(img_lbl.geometry().topLeft())
            if not px_rect.contains(pt):
                dlg.accept()
        outer.mousePressEvent = _backdrop_press

        dlg.exec()

        # Viewer closed (✕, backdrop click, or shelve's accept()) — release
        # the references so the full-screen source pixmap can be collected.
        if getattr(self, "_modal_viewer_dlg", None) is dlg:
            self._modal_viewer_dlg = None
        if getattr(self, "_modal_src", None) is _src:
            self._modal_src = None

    def _open_image_cache_folder(self):
        """Open the icon cache folder for this game in the system file manager."""
        try:
            # Build the game-specific cache path
            from core.constants import get_install_folder_name
            if self._editing_entry:
                game_folder = get_install_folder_name(
                    self._editing_entry.exe_path or "",
                    self._editing_entry.name,
                    self._editing_entry.id,
                    self._editing_entry.computed_folder_name,
                )
            else:
                exe = self._exe_edit.text().strip() if hasattr(self, '_exe_edit') else ""
                name = self._name_edit.text().strip() if hasattr(self, '_name_edit') else ""
                game_folder = get_install_folder_name(exe, name, "", None)
            cache_path = _ICON_CACHE_DIR / game_folder
            # Track a folder we are about to create (e.g. "Unknown" while the
            # name field is still empty) so closing without saving removes it.
            if not cache_path.exists():
                self._created_icon_dirs.add(cache_path)
            cache_path.mkdir(parents=True, exist_ok=True)
            open_in_file_manager(cache_path)
        except Exception as e:
            logger.debug(f"Failed to open cache folder: {e}")

    def _browse_image(self):
        from ui.widgets.file_pickers import pick_file
        path = pick_file(self, t('add_game.select_cover_image'),
                         "Images (*.png *.jpg *.jpeg *.webp *.bmp *.avif)")
        if path:
            # Use original path directly (no copy)
            self._image_path = path
            # Add to existing detected images (don't replace)
            if path not in self._detected_images:
                self._detected_images.append(path)
            self._current_image_idx = self._detected_images.index(path)
            self._update_image_preview(path)
            self._update_nav_buttons()
    
    def _prev_image(self):
        if not self._detected_images or self._current_image_idx <= 0:
            return
        self._current_image_idx -= 1
        path = self._detected_images[self._current_image_idx]
        self._image_path = path
        self._update_image_preview(path)
        self._update_nav_buttons()

    def _next_image(self):
        if not self._detected_images or self._current_image_idx >= len(self._detected_images) - 1:
            return
        self._current_image_idx += 1
        path = self._detected_images[self._current_image_idx]
        self._image_path = path
        self._update_image_preview(path)
        self._update_nav_buttons()

    def _is_downloaded_image(self, path: str) -> bool:
        """Return True if *path* is a cached/downloaded image (not from install dir)."""
        if not path:
            return False
        return str(path).startswith(str(_ICON_CACHE_DIR))

    def _image_removal_kind(self, path: str) -> str:
        """What the trash button can meaningfully do to *path*.

        ``"cache"`` — SaveSync downloaded it into its own icon cache. Ours to
        delete, and deleting is the only way to be rid of it: a cover left in
        the cache is picked straight back up into the carousel.

        ``"install"`` — a file that ships WITH THE GAME, found beside its
        executable. Not ours to delete, and dropping it from the list would
        not stick either — the next scan of the install folder finds it again
        and puts it back. There is nothing a trash button could usefully do
        here, so it is not offered at all.

        ``"user"`` — the person's own file, picked with Browse from anywhere
        else. Removable from the carousel, never touched on disk.
        """
        if not path:
            return "user"
        if self._is_downloaded_image(path):
            return "cache"
        try:
            from core import is_relative_to
            exe = self._exe_edit.text().strip() if hasattr(self, "_exe_edit") else ""
            if exe:
                install_dir = Path(exe).parent.resolve()
                if is_relative_to(Path(path).resolve(), install_dir):
                    return "install"
        except (OSError, ValueError):
            pass
        return "user"

    def _remove_current_image_from_carousel(self):
        """Remove current image from carousel.

        Cache/downloaded images are physically deleted.
        Custom images set via Browse are only removed from the list — the
        file on disk is never deleted because it belongs to the user.
        Every removal is confirmed via a dialog (even non-cached), so the
        user cannot accidentally lose track of which cover is shown.

        The two cases get their own wording, because they are not the same
        act and one message could only be right about one of them. The old
        text announced a permanent deletion for both, which was a plain
        untruth for the user's own file — the very reassurance a person
        needs before pressing a trash icon over a photo of their own.
        """
        if not self._image_path:
            return
        kind = self._image_removal_kind(self._image_path)
        if kind == "install":
            return          # no trash is offered for these — see _update_nav_buttons
        is_cache = kind == "cache"
        # Confirm ALL removals — previously only cached images got a dialog,
        # so removing a Browse-added image silently dropped it (bug report).
        from PySide6.QtWidgets import QMessageBox
        from ui.modal_helpers import question_window_modal
        reply = question_window_modal(
            self, t("add_game.remove_image_title"),
            t("add_game.remove_image_confirm" if is_cache
              else "add_game.remove_image_confirm_local"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        if is_cache:
            try:
                Path(self._image_path).unlink(missing_ok=True)
            except Exception:
                pass
        # Always remove from carousel list
        if self._image_path in self._detected_images:
            self._detected_images.remove(self._image_path)
        n = len(self._detected_images)
        self._current_image_idx = max(0, min(self._current_image_idx, n - 1)) if n else -1
        if n:
            new_path = self._detected_images[self._current_image_idx]
            self._image_path = new_path
            self._update_image_preview(new_path)
        else:
            self._image_path = None
            self._img_preview.setPixmap(QPixmap())
            self._img_preview.setText("🎮")
        self._update_nav_buttons()

    def _update_nav_buttons(self):
        """Update left/right nav buttons, counter, and trash overlay based on current state."""
        n = len(self._detected_images)
        idx = self._current_image_idx
        self._img_prev_btn.setEnabled(idx > 0)
        self._img_next_btn.setEnabled(idx < n - 1)
        if n > 1:
            self._img_counter.setText(f"{idx + 1} / {n}")
        elif n == 1:
            self._img_counter.setText("1 / 1")
        # Trash only where removing means something. An image that ships
        # inside the game's own folder is neither ours to delete nor possible
        # to drop for good — the next scan of that folder re-detects it — so
        # the button is hidden rather than offered and then ignored.
        current_path = self._detected_images[idx] if 0 <= idx < n else ""
        show_trash = bool(current_path) and self._image_removal_kind(current_path) != "install"
        if hasattr(self, '_img_trash_overlay'):
            self._img_trash_overlay.setVisible(show_trash)
        else:
            self._img_counter.setText("")

    def _update_image_preview(self, path: str):
        try:
            px = viewer_pixmap(path)
            if not px.isNull():
                px = scaled_for_screen(px, 90, 56)
                self._img_preview.setPixmap(px)
                self._img_preview.setText("")
                return
        except Exception:
            pass
        self._img_preview.setText("🎮")

    def _ensure_cached_icon(
        self, image_path: str | None,
        exe_path: str, game_name: str, game_id: str,
        computed_folder_name: str | None,
    ) -> str | None:
        """Return the icon path to persist in the library.

        Images that already live inside the icon cache are returned as-is.
        External images (browsed from the filesystem or detected near the
        exe) are **not** copied or modified — the original path is stored
        directly so the user's files are never touched.
        """
        if not image_path:
            return None
        if not Path(image_path).exists():
            return None
        return image_path

    # ── Browse ────────────────────────────────────────────────────────────────

    def _resolve_launcher_url(self, url_or_path: str) -> tuple[Optional[str], Optional[str]]:
        """Parse a launcher URL for its appid — no disk walk.

        The fuzzy exe search is deliberately NOT done here: it blocks the GUI
        for many seconds. Callers must keep the URL as ``exe_path`` and use
        ``MainWindow.schedule_launcher_exe_resolve`` (or
        ``_resolve_exe_from_url_async`` while the dialog is open) instead.
        """
        url_or_path = url_or_path.strip()
        if not url_or_path:
            return None, None

        try:
            from core.resolvers import get_appid_from_url, is_launcher_url
            if not is_launcher_url(url_or_path):
                return None, None
            return None, get_appid_from_url(url_or_path)
        except Exception as e:
            logger.error(f"Error resolving launcher URL: {e}")
            return None, None

    def _new_small_menu(self):
        """Styled QMenu shared by the exe "+" menu and the version picker —
        same look as the equivalent menus in game_items.py/overlay.py."""
        from PySide6.QtWidgets import QMenu
        menu = QMenu(self)
        menu.setStyleSheet(
            f"QMenu{{background:{palette('bg_card')};color:{palette('text')};"
            f"border:1px solid {palette('border_hover')};border-radius:10px;padding:6px;}}"
            f"QMenu::item{{padding:5px 14px;border-radius:6px;font-size:{scaled(11, self)}px;}}"
            f"QMenu::item:selected{{background:{palette('accent')};color:{palette('accent_text')};}}"
        )
        return menu

    def _staged_all_exe_paths(self) -> list:
        """(path, label) pairs for THIS session: whatever's in the exe field
        right now (the primary) first, then every staged extra version.
        Mirrors GameEntry.all_exe_paths() but reads the live field instead
        of a saved entry, since a new/being-edited game may not exist yet."""
        from core.library import derive_exe_version_label
        out = []
        seen = set()
        primary = self._exe_edit.text().strip()
        if primary:
            out.append((primary, derive_exe_version_label(primary)))
            seen.add(primary.casefold())
        for p, lbl in self._exe_versions.items():
            key = p.casefold()
            if key in seen:
                continue
            seen.add(key)
            out.append((p, lbl or derive_exe_version_label(p)))
        return out

    def _position_exe_version_btn(self):
        btn = getattr(self, '_exe_version_btn', None)
        if btn is None:
            return
        w, h = self._exe_edit.width(), self._exe_edit.height()
        bw, bh = btn.width(), btn.height()
        # As low as this parenting allows without clipping: btn is a CHILD
        # of _exe_edit, and Qt clips a child to its parent's own rect — a
        # y past (h - bh) would cut the button's own bottom off rather
        # than making it hang visibly lower. Flush against the exact
        # bottom edge is the floor; genuinely floating below the field
        # would need reparenting it onto whatever contains the exe row
        # instead, which risks losing scroll-sync with the rest of this
        # panel's (scrollable) body — a bigger, riskier change than this
        # one-line move, so left alone for now rather than guessed at.
        btn.move(max(0, (w - bw) // 2), max(0, h - bh))

    def _refresh_exe_version_controls(self):
        paths = self._staged_all_exe_paths()
        multi = len(paths) > 1
        self._exe_version_btn.setVisible(multi)
        if multi:
            self._position_exe_version_btn()

    def _exe_plus_clicked(self):
        """'+' next to the exe Browse button — plain Browse when there's
        nothing to branch on yet; once a path is already set, a choice
        between tracking a second version and replacing the current one."""
        has_exe = bool(self._exe_edit.text().strip())
        can_merge = self._can_merge()
        if not has_exe and not can_merge:
            self._browse_exe()
            return
        menu = self._new_small_menu()
        if has_exe:
            menu.addAction(t('add_game.exe_add_version'), self._browse_new_exe_version)
            menu.addAction(t('add_game.exe_overwrite'), lambda: self._browse_exe())
        else:
            menu.addAction(t('add_game.browse'), lambda: self._browse_exe())
        if can_merge:
            menu.addAction(t('add_game.exe_merge'), self._pick_cards_to_merge)
        menu.exec(self._exe_add_btn.mapToGlobal(self._exe_add_btn.rect().bottomLeft()))

    def _can_merge(self) -> bool:
        """Merging is offered while editing a card of a library that has another one."""
        return bool(self._editing_entry) and len(get_library().all_game_ids() - {self._editing_entry.id}) > 0

    def _pick_cards_to_merge(self):
        """The list of the other cards; what is ticked is staged for Save (see _apply_staged_merges)."""
        from ui.dialogs.merge_card_dialog import MergeCardDialog
        entry = self._editing_entry
        dlg = MergeCardDialog(entry.id, self._name_edit.text().strip() or entry.name,
                              staged=[gid for gid, _n in self._merges], parent=self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        lib = get_library()
        chosen = []
        for gid in dlg.chosen_ids():
            other = lib.get_by_id(gid)
            if other is not None:
                chosen.append((gid, other.name))
        self._merges = chosen
        if not chosen:
            self._status_lbl.setText("")
            return
        self._status_lbl.setText(t('add_game.exe_merge_pending', names=", ".join(n for _g, n in chosen)))
        self._status_lbl.setStyleSheet(f"color:{palette('accent')};font-size:{scaled(12, self)}px;")

    def _apply_staged_merges(self, entry):
        """Save-time half of the merge: every staged card is absorbed into this one, after the rest of
        the edit has been stored (a version joining before that would be taken for one just added by
        this dialog). Returns the card as stored now."""
        if not self._merges:
            return entry
        from core.merge_cards import merge_cards
        for gid, name in self._merges:
            try:
                out = merge_cards(entry.id, gid)
            except Exception:
                logger.exception(f"Could not merge '{name}' into '{entry.name}'")
                continue
            if out.keep is not None:
                entry = out.keep
            if out.merged and out.in_cloud:
                self._merge_cloud = True
            if out.reason == "playing":
                warning_window_modal(self, t('app.name'), t('add_game.merge_skipped_playing', name=name))
            elif out.reason == "backups_left":
                warning_window_modal(self, t('app.name'), t('add_game.merge_skipped_backups', name=name))
        self._merges = []
        return entry

    def _browse_new_exe_version(self):
        """Pick an exe to track as an EXTRA version. Unlike _browse_exe this
        never touches the primary field, name, or cover art — it only stages
        an entry in self._exe_versions for Save to persist."""
        from core.resolvers import executable_name_filter
        dlg = _ExePickerDialog(
            self, t('add_game.select_executable'), executable_name_filter())
        if dlg.exec() != QFileDialog.DialogCode.Accepted:
            return
        _sel = dlg.selectedFiles()
        path = _sel[0] if _sel else ""
        if not path:
            return
        primary = self._exe_edit.text().strip()
        if primary and path.casefold() == primary.casefold():
            return
        from core.library import derive_exe_version_label
        self._exe_versions[path] = derive_exe_version_label(path)
        self._refresh_exe_version_controls()

    def _exe_version_display_label(self, path: str, stored_label: str) -> str:
        """The version typed for *path* in the version chip, when there is one
        (see _on_version_edited) - the chip and its menu row never disagree.
        Else the actual VERSION token for *path* ("v2.70b"), not the stored
        label — confirmed the stored one is frequently just the exe's own
        immediate parent folder name (derive_exe_version_label only ever
        checked ONE level up), which for a release nested one folder
        deeper than its own versioned name ("Some Game Title v2.70b/Some/
        Game.exe") is just "Some" — the inner folder — carrying no
        version at all, while the actual version sits on the OUTER folder.
        find_version_near does the same nested-release walk
        derive_display_name itself uses (see its own docstring) and
        returns the version alone, exactly what a menu row needs here —
        the game's own name is already redundant with the dialog it's
        sitting in. Falls back to the stored label only when nothing
        genuinely reads as a version anywhere near the exe at all."""
        from core.library import manual_version
        from core.save_detector import find_version_near
        return manual_version(self._version_overrides, path) or find_version_near(path) or stored_label

    def _show_exe_version_menu(self):
        """▾ picker: every tracked version, one per row, primary checked —
        AND, on the same row, the trash icon that used to sit in its own
        button elsewhere in the dialog. One dropdown, one place to look,
        instead of a version list here and a delete control somewhere
        else entirely. Sized to the exe field's own width and dropped
        from its bottom-left, so it visually continues the field it
        belongs to rather than a narrow menu hanging off a 16px arrow.

        Each row is a small custom widget (QWidgetAction), not a plain
        QAction: a plain action can only ever have ONE click meaning for
        the whole row, and this needs two — clicking the row's text
        applies that version, clicking its own trash icon deletes it —
        without either one accidentally triggering the other.
        """
        paths = self._staged_all_exe_paths()
        if len(paths) <= 1:
            return
        from PySide6.QtWidgets import QWidgetAction
        menu = self._new_small_menu()
        menu.setFixedWidth(self._exe_edit.width())
        primary = self._exe_edit.text().strip()
        for path, label in paths:
            is_primary = bool(primary) and path.casefold() == primary.casefold()
            version = self._exe_version_display_label(path, label)
            row = _ExeVersionMenuRow(version, path, is_primary=is_primary, parent=menu)
            row.setToolTip(path)
            # Every row applies — the one that is already the primary too: a
            # game can be on one version while its save folders still name
            # another (a version registered from the overlay moves them), and
            # picking the current one is how they are pointed back at it.
            row.apply_requested.connect(
                lambda p=path, m=menu: (self._apply_exe_version_from_menu(p), m.close()))
            if not is_primary:
                row.split_requested.connect(
                    lambda p=path, m=menu: (self._apply_exe_split(p), m.close()))
                row.delete_requested.connect(
                    lambda p=path, m=menu: (self._apply_exe_removal(p), m.close()))
            action = QWidgetAction(menu)
            action.setDefaultWidget(row)
            menu.addAction(action)
        menu.exec(self._exe_edit.mapToGlobal(self._exe_edit.rect().bottomLeft()))

    def _apply_exe_version_from_menu(self, path: str):
        """Promote *path* (a staged secondary version) to primary. The
        current primary is staged as a version in its place — nothing
        tracked is lost, just relabelled which one is "the" exe. Only
        touches this dialog's own staged fields; textChanged on the exe
        field (_on_exe_changed) reacts exactly as it would to the field
        being retyped by hand, and Save's own exe-path-change handling
        (rebasing save_paths, etc.) takes it from there."""
        old_primary = self._exe_edit.text().strip()
        if old_primary and old_primary.casefold() == path.casefold():
            # Already the version in use: only its save folders may lag behind.
            self._align_path_rows_to_primary()
            self._stage_switch_saves()
            return
        from core.library import derive_exe_version_label
        self._exe_versions.pop(path, None)
        if old_primary and old_primary.casefold() != path.casefold():
            self._exe_versions[old_primary] = derive_exe_version_label(old_primary)
        self._exe_edit.setText(path)
        self._refresh_exe_version_controls()
        self._align_path_rows_to_primary()
        self._stage_switch_saves()

    # ── Switching version: what happens to the saves ─────────────────────
    #
    # The rows under "Your save folders" move onto the version picked (above); the save
    # DATA follows when the dialog is saved (_carry_saves_after_exe_change). What it will
    # do is settled here, at the pick - where the choice is made - and each row says so:
    # a folder with nothing in it receives the saves, one that already holds them is left
    # alone, and one with different saves of its own is asked about once: MERGE the
    # saves of the version being left into it (every one of them ends up there, same-named
    # files replaced after a copy is set aside, nothing removed) or keep it as it is.
    # Nothing is touched before Save, so Cancel leaves everything as it was; a folder that
    # is unticked is not tracked and is never carried.

    def _path_rows(self):
        for i in range(self._paths_layout.count()):
            item = self._paths_layout.itemAt(i)
            w = item.widget() if item else None
            if isinstance(w, PathRow):
                yield w

    def _stage_switch_saves(self) -> None:
        """Settle what Save will do with the saves of each folder moved onto the version picked. A folder
        that holds saves of its own has to be compared with the one they come from - every file of both
        read and hashed, which takes a while for big saves - so that is done on a thread of its own (the
        rows say "checking" meanwhile) and the rest, the question included, follows on this one
        (_finish_staging)."""
        from core.library import path_has_content
        entry = self._editing_entry
        self._switch_gen += 1
        gen = self._switch_gen
        self._switch_state = {}
        self._switch_checking = set()
        compare = []
        if entry is not None:
            prev = set(entry.save_paths or [])
            unticked = {w._path for w in self._path_rows() if not w.is_checked()}
            for origin, current in self._ui_moved.items():
                if origin not in prev:
                    continue
                old_p, new_p = Path(origin), Path(current)
                if not path_has_content(old_p):
                    continue
                if current in unticked:
                    self._switch_state[(origin, current)] = "unticked"      # (not tracked: not carried, and the row says so)
                elif not path_has_content(new_p):
                    self._switch_state[(origin, current)] = "copy"
                else:
                    compare.append((origin, current))
        if not compare:
            self._finish_staging()
            return
        self._switch_checking = set(compare)
        self._refresh_switch_notes()

        def work():
            from core.library import save_data_covered
            covered = {}
            for origin, current in compare:
                covered[(origin, current)] = save_data_covered(Path(origin), Path(current))
            try:
                self._switch_checked.emit(gen, covered)
            except RuntimeError:
                pass                            # (the dialog is gone)
        threading.Thread(target=work, name="add-game-compare-saves", daemon=True).start()

    def _on_switch_checked(self, gen: int, covered: dict) -> None:
        if gen != self._switch_gen:
            return                              # (another version was picked since, or Save has taken it over)
        self._switch_checking = set()
        for pair, same in covered.items():
            self._switch_state[pair] = "same" if same else "differs"
        if self.isVisible():
            self._finish_staging()
        else:
            # (closed with the comparison still running: nobody to ask. Save asks, if it comes to that)
            self._refresh_switch_notes()

    def _finish_staging(self) -> None:
        """The comparison is done: ask once about the folders that differ, and show what Save will do."""
        differing = [k for k, v in self._switch_state.items() if v == "differs"]
        # (an answer belongs to the pair of folders it was given for)
        self._switch_choice = {k: v for k, v in self._switch_choice.items() if k in self._switch_state}
        pending = [k for k in differing if k not in self._switch_choice]
        if pending:
            merge = self._ask_carry_saves(
                'add_game.exe_switch_conflict_msg',
                yes_key='add_game.exe_switch_merge',
                no_key='add_game.exe_switch_keep',
                title_key='add_game.exe_switch_conflict_title')
            for k in pending:
                self._switch_choice[k] = "merge" if merge else "keep"
        self._refresh_switch_notes()

    def _refresh_switch_notes(self) -> None:
        """The line under each save folder that is to receive saves, saying what Save will do."""
        rows = {w._path: w for w in self._path_rows()}
        for w in rows.values():
            w.set_note("")
        for origin, current in self._switch_checking:
            row = rows.get(current)
            if row is not None:
                row.set_note(t('add_game.switch_note_checking'), "muted")
        for (origin, current), state in self._switch_state.items():
            row = rows.get(current)
            if row is None:
                continue
            src = "/".join(Path(origin).parts[-2:])
            if not row.is_checked():
                row.set_note(t('add_game.switch_note_unticked'), "muted")
            elif state == "copy":
                row.set_note(t('add_game.switch_note_copy', src=src), "accent")
            elif state == "same":
                row.set_note(t('add_game.switch_note_same', src=src), "muted")
            elif self._switch_choice.get((origin, current)) == "merge":
                row.set_note(t('add_game.switch_note_merge', src=src), "accent")
            elif self._switch_choice.get((origin, current)) == "keep":
                row.set_note(t('add_game.switch_note_keep'), "muted")
            else:
                row.set_note(t('add_game.switch_note_ask'), "muted")

    def _align_path_rows_to_primary(self) -> bool:
        """Point "Your save folders" at the version in use: a save folder that
        lives in another tracked version's install folder moves onto the
        primary's — shown now, so the list says where THIS version keeps its
        saves, the same reading Save applies to a moved exe. A folder elsewhere
        (a profile folder) stays as it is, and so does one that is only near a
        version (a shared parent) unless the folder it would become exists.
        True when a row moved."""
        from core.library import rebase_path_for_new_exe
        primary = self._exe_edit.text().strip()
        if not primary:
            return False
        moved = False
        for p in list(self._save_paths):
            for version in list(self._exe_versions):
                if version.casefold() == primary.casefold():
                    continue
                hit = rebase_path_for_new_exe(version, primary, p)
                if hit is None or hit[0] == p:
                    continue
                try:
                    inside = Path(version).resolve().parent in Path(p).resolve().parents \
                        or Path(version).resolve().parent == Path(p).resolve()
                except (OSError, ValueError):
                    inside = False
                if not inside and not Path(hit[0]).exists():
                    continue
                self._replace_path_row(p, hit[0], hit[1])
                moved = True
                break
        return moved

    def _replace_path_row(self, old: str, new: str, chain: str = "") -> None:
        """Show *new* in the place of the row for *old*, keeping its ticked
        state. Not _remove_path: that records the path as one the person threw
        away, which it is not."""
        row = next((w for i in range(self._paths_layout.count())
                    if isinstance(w := (self._paths_layout.itemAt(i).widget()
                                        if self._paths_layout.itemAt(i) else None), PathRow)
                    and w._path == old), None)
        if row is None:
            return
        checked, detected = row.is_checked(), bool(row.property("detected"))
        self._paths_layout.removeWidget(row)
        row.deleteLater()
        if old in self._save_paths:
            self._save_paths.remove(old)
        already = new in self._save_paths
        if not already:
            self._add_path(new, detected=detected)
            added = next((w for i in range(self._paths_layout.count())
                          if isinstance(w := (self._paths_layout.itemAt(i).widget()
                                              if self._paths_layout.itemAt(i) else None), PathRow)
                          and w._path == new), None)
            if added is not None and not checked:
                added.set_checked(False)
        # Where it started, whatever it went through on the way.
        origin = next((o for o, cur in self._ui_moved.items() if cur == old), old)
        if new == origin:
            self._ui_moved.pop(origin, None)
        else:
            self._ui_moved[origin] = new
        if chain:
            self._ui_chains[new] = chain
        self._paths_empty_lbl.setVisible(not self._save_paths)

    def _apply_exe_split(self, path: str):
        """🔀 on a version: it stops being one of this game's versions and is
        staged to become a library card of its own when the dialog is saved
        (see _create_split_entries). Nothing happens before Save — cancelling
        the dialog leaves the version where it was."""
        label = self._exe_versions.get(path, "")
        self._exe_versions = {
            p: lbl for p, lbl in self._exe_versions.items()
            if p.casefold() != path.casefold()
        }
        if not any(p.casefold() == path.casefold() for p, _ in self._exe_splits):
            self._exe_splits.append((path, label))
        self._refresh_exe_version_controls()
        from core.save_detector import display_name_for_added_file
        self._status_lbl.setText(t('add_game.exe_split_pending',
                                   name=display_name_for_added_file(path)))
        self._status_lbl.setStyleSheet(
            f"color:{palette('accent')};font-size:{scaled(12, self)}px;")

    def _create_split_entries(self, source_entry) -> None:
        """Save-time half of the split: every staged version becomes its own
        library entry — the executable, its own save location when it has one,
        and a name taken fresh from the executable (see build_split_entry)."""
        if not self._exe_splits:
            return
        from core.library import build_split_entry
        lib = get_library()
        primary = source_entry.exe_path or ""
        for path, _label in self._exe_splits:
            try:
                new = build_split_entry(path, primary, source_entry.save_paths)
                from core.library import manual_version
                typed = manual_version(self._version_overrides, path)
                if typed:
                    new.version_overrides = {path: typed}       # (the version typed for it goes with it)
                new.computed_folder_name = lib.unique_folder_name(
                    new.computed_folder_name, new.id)
                lib.add_game(new)
                logger.info(f"Split '{path}' off '{source_entry.name}' as '{new.name}'")
            except Exception:
                logger.exception(f"Could not split {path!r} off '{source_entry.name}'")
        self._exe_splits = []

    def _apply_exe_removal(self, path: str):
        """Drop a tracked version — never reachable for the current
        primary (its row has no trash icon at all; remove_exe_version
        can't touch it anyway, see its own docstring — replacing it is
        what Overwrite, not deletion, is for)."""
        self._exe_versions = {
            p: lbl for p, lbl in self._exe_versions.items()
            if p.casefold() != path.casefold()
        }
        self._refresh_exe_version_controls()

    def _browse_exe(self, start_dir: str = ""):
        # Qt widget dialog, ONE window: a folder shortcut navigates in place
        # (see _ExePickerDialog) — reopening a fresh native dialog per hop
        # lost the navigation history ("back" stopped working).
        from core.resolvers import executable_name_filter
        dlg = _ExePickerDialog(
            self, t('add_game.select_executable'),
            executable_name_filter(),
        )
        if start_dir:
            dlg.setDirectory(start_dir)
        if dlg.exec() != QFileDialog.DialogCode.Accepted:
            return
        _sel = dlg.selectedFiles()
        path = _sel[0] if _sel else ""
        if path:
            # Extract name and directory from shortcut filename (e.g., "My Game.url" -> "My Game").
            # For plain executables, a generic stem ("game", "launcher"…) is
            # replaced with the install-folder name so the game is never
            # proposed as "Game" or "Launcher".
            self._shortcut_name = None
            self._shortcut_dir = None
            from core.save_detector import display_name_for_added_file
            filename = display_name_for_added_file(path)
            if filename:
                self._shortcut_name = filename
                # Store the shortcut's directory for exe search
                self._shortcut_dir = str(Path(path).parent)
                # Auto-fill name field if empty
                if not self._name_edit.text().strip():
                    self._name_edit.setText(filename)
            
            # If .url file, read the URL from it
            if path.lower().endswith('.url'):
                try:
                    with open(path, 'r', encoding='utf-8') as f:
                        content = f.read()
                    for line in content.splitlines():
                        if line.lower().startswith('url='):
                            url = line[4:].strip()
                            if url:
                                self._appid_edit.setText(url)
                                self._seed_fingerprint_from_path(url)   # infer source from launcher URL
                                self._resolve_exe_from_url_async(url)
                                return
                except Exception as e:
                    logger.warning(f"Failed to read .url file: {e}")
            elif path.lower().endswith('.desktop'):
                # Linux launcher: same role as .lnk — resolve to what it starts.
                from core.resolvers import resolve_desktop_entry
                target = resolve_desktop_entry(path)
                if target and target != path:
                    self._exe_edit.setText(target)
                    self._detect_btn.setEnabled(True)
                    self._seed_fingerprint_from_path(target)
                    self._auto_detect_image(target)
                    return
            elif path.lower().endswith('.lnk'):
                from core.resolvers import resolve_lnk_target
                target = resolve_lnk_target(path)
                if target and target != path:
                    self._exe_edit.setText(target)
                    self._detect_btn.setEnabled(True)
                    self._seed_fingerprint_from_path(target)   # infer source from resolved exe
                    self._auto_detect_image(target)
                    return
            self._exe_edit.setText(path)
            self._detect_btn.setEnabled(True)
            self._seed_fingerprint_from_path(path)             # infer source from exe path
            self._auto_detect_image(path)

    # ── Drag & drop from Desktop ──────────────────────────────────────────

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event):
        urls = [u for u in event.mimeData().urls() if u.isLocalFile()]
        if not urls:
            return
        path = urls[0].toLocalFile()
        p = Path(path)
        # Platform-aware (see core.resolvers.is_addable_file): .exe/.bat/.cmd
        # + .lnk/.url on Windows, exec-bit binaries + .sh/.AppImage/.x86_64
        # + .desktop on Linux, .app bundles + .command on macOS. Each
        # platform accepts only what it can actually launch.
        from core.resolvers import is_addable_file, resolve_desktop_entry
        if not is_addable_file(path):
            return
        event.acceptProposedAction()
        # Generic exe stems ("nw", "game", "launcher"…) fall back to the
        # install-folder name; shortcut filenames are kept as-is (shared helper).
        from core.save_detector import display_name_for_added_file
        _display = display_name_for_added_file(path)
        self._shortcut_name = _display
        self._shortcut_dir = str(p.parent)
        if not self._name_edit.text().strip():
            self._name_edit.setText(_display)
        if p.suffix.lower() == '.url':
            try:
                content = p.read_text(encoding='utf-8')
                for line in content.splitlines():
                    if line.lower().startswith('url='):
                        url = line[4:].strip()
                        if url:
                            self._appid_edit.setText(url)
                            self._seed_fingerprint_from_path(url)   # infer source from launcher URL
                            self._resolve_exe_from_url_async(url)
                            return
            except Exception as e:
                logger.warning(f"Failed to read .url file: {e}")
        elif p.suffix.lower() == '.desktop':
            # Linux launcher: same role as .lnk — resolve to what it starts.
            target = resolve_desktop_entry(path)
            if target and target != path:
                self._exe_edit.setText(target)
                self._detect_btn.setEnabled(True)
                self._seed_fingerprint_from_path(target)
                self._auto_detect_image(target)
                return
        elif p.suffix.lower() == '.lnk':
            from core.resolvers import resolve_lnk_target
            target = resolve_lnk_target(path)
            _t_clean = (target or "").strip().strip('"')
            if _t_clean and _t_clean != path and Path(_t_clean).is_dir():
                # Folder shortcut: not a game — the target folder becomes the
                # search hint and the file picker opens inside it, mirroring
                # the browse flow (a directory must never land in the exe
                # field).
                self._shortcut_dir = _t_clean
                self._browse_exe(start_dir=_t_clean)
                return
            if target and target != path:
                self._exe_edit.setText(target)
                self._detect_btn.setEnabled(True)
                self._seed_fingerprint_from_path(target)   # infer source from resolved exe path
                self._auto_detect_image(target)
                return
        self._exe_edit.setText(path)
        self._detect_btn.setEnabled(True)
        self._seed_fingerprint_from_path(path)             # infer source from exe path
        self._auto_detect_image(path)

    def _on_name_changed(self, text: str):
        """Enable/disable web search button based on name field + bg mutex."""
        self._sync_bg_action_gates()
        self._icon_folder_timer.start()

    def _sync_bg_action_gates(self):
        """Gate Save + search / URL-fetch / detect while a bg op runs.

        Form fields and manual save-path rows stay editable; Cancel stays
        available. Save is locked so a mid-flight search cannot be committed -
        but not for pictures still coming in: those carry on after Save, into
        the game it has just stored (see _detach_pictures).
        """
        busy = self._has_shelvable_work()
        if hasattr(self, "_add_btn"):
            self._add_btn.setEnabled(not self._save_blocked())
        name_ok = bool(self._name_edit.text().strip()) if hasattr(self, "_name_edit") else False
        if hasattr(self, "_web_search_btn"):
            self._web_search_btn.setEnabled((not busy) and name_ok)
        if hasattr(self, "_url_fetch_btn"):
            self._url_fetch_btn.setEnabled(not busy)
        if hasattr(self, "_detect_btn") and not self._detection_in_progress:
            exe = self._exe_edit.text().strip() if hasattr(self, "_exe_edit") else ""
            name = self._name_edit.text().strip() if hasattr(self, "_name_edit") else ""
            from core.resolvers import is_launcher_url
            can_detect = (not busy) and bool(name or exe) and not (exe and is_launcher_url(exe))
            self._detect_btn.setEnabled(can_detect)
        if hasattr(self, "_extended_scan_btn"):
            if busy or self._detection_in_progress:
                self._extended_scan_btn.setEnabled(False)

    def _find_game_by_launcher(self, url: str = "", appid: str = ""):
        """Library entry already registered for this launcher URL / appid.

        Deliberately a STRING comparison, not get_by_exe(): a launcher URL is
        not a filesystem path, and Path("steam://…").resolve() turns it into
        nonsense relative to the cwd. An auto-added launcher game keeps the
        raw URL in `appid` (see MainWindow._auto_add_game_from_overlay) while
        one added through this dialog before its URL could be resolved keeps
        it in `exe_path` — so both fields are checked, plus the bare appid.
        """
        from core.resolvers import is_launcher_url
        url = (url or "").strip()
        # Only a real launcher URL may be compared against exe_path below —
        # otherwise passing a plain path here would "match" any game that
        # simply has that exe, which is get_by_exe's job, not this one.
        url_cf = url.casefold() if (url and is_launcher_url(url)) else ""
        appid_cf = (appid or "").strip().casefold()
        if not url_cf and not appid_cf:
            return None
        try:
            games = get_library().all_games()
        except Exception:
            return None
        for g in games:
            if self._editing_entry and g.id == self._editing_entry.id:
                continue
            g_appid = (g.appid or "").strip().casefold()
            g_exe = (g.exe_path or "").strip().casefold()
            if url_cf and (g_appid == url_cf or g_exe == url_cf):
                return g
            # The bare id ("413150") is only meaningful in the appid field —
            # matching it against exe_path would be a coincidence, not a game.
            if appid_cf and g_appid == appid_cf:
                return g
        return None

    def _report_already_in_library(self, existing) -> None:
        """Tell the user this game is already there and stop the add flow."""
        self._status_lbl.setText(t('add_game.game_exists_with_appid', name=existing.name))
        fs = scaled(12, self)
        self._status_lbl.setStyleSheet(f"color:{palette('warning')};font-size:{fs}px;")
        logger.info(f"Launcher target already in library: {existing.name} ({existing.id})")

    def _resolve_exe_from_url_async(self, url: str, timeout: int = 30):
        """Start async resolution of URL to exe path.

        Search strategy (same for all launchers):
        1. Suggested paths: extra_watch_paths + launcher directories
        2. Shortcut's own directory (where the .url file was selected)
        3. Common game directories: all Program Files/Program Files (x86) across drives

        Args:
            url: Launcher URL to resolve.
            timeout: Maximum seconds before resolution is abandoned.
        """
        import time
        from core.resolvers import find_executable_by_fuzzy_name
        from core.resolvers import parse_launcher_url, get_appid_from_url

        # Already in the library? Say so NOW, before the fuzzy search: the
        # search can take up to 30s of disk walking to land on an exe the
        # duplicate check would reject anyway — and on a URL it can't resolve
        # it may land on an unrelated exe, which is precisely how a second
        # entry for the same game used to get created.
        if not self._editing_entry:
            existing = self._find_game_by_launcher(url, get_appid_from_url(url) or "")
            if existing is not None:
                self._report_already_in_library(existing)
                self._exe_edit.setPlaceholderText("")
                return

        # One bg op per card — web search / detect must not race URL→exe.
        if self._has_shelvable_work():
            return

        # Progress only — form fields and manual paths stay editable.
        self._search_progress.setVisible(True)
        self._exe_resolve_active = True
        self._bg_work_kind = "exe"
        self._emit_bg_status("running")
        self._sync_bg_action_gates()

        def update_placeholder(text: str):
            self._placeholder_signal.emit(text)

        def _re_enable_buttons():
            self._exe_resolve_active = False
            from PySide6.QtCore import QMetaObject, Qt
            QMetaObject.invokeMethod(
                self._search_progress, "hide",
                Qt.ConnectionType.QueuedConnection,
            )
            QTimer.singleShot(0, self._sync_bg_action_gates)
            if not self._web_search_active and not self._detection_in_progress:
                try:
                    self.background_idle.emit()
                except RuntimeError:
                    pass
        
        # Update placeholder immediately from main thread
        self._exe_edit.setPlaceholderText(t('add_game.exe_searching'))
        
        def _build_search_paths() -> list[Path]:
            from core.resolvers import _get_suggested_exe_search_paths
            import os
            
            paths = _get_suggested_exe_search_paths()
            
            if self._shortcut_dir:
                sd = Path(self._shortcut_dir)
                if sd.exists() and sd not in paths:
                    paths.insert(0, sd)
            
            if os.name == 'nt':
                added = {str(p) for p in paths}
                for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
                    drive = f"{letter}:/"
                    if not Path(drive).exists():
                        continue
                    for sub in ["Program Files", "Program Files (x86)", "ProgramData"]:
                        p = Path(drive) / sub
                        if p.exists() and str(p) not in added:
                            paths.append(p)
                            added.add(str(p))
                    users = Path(drive) / "Users"
                    if users.exists():
                        for user_dir in users.iterdir():
                            games_dir = user_dir / "Games"
                            if games_dir.exists() and str(games_dir) not in added:
                                paths.append(games_dir)
                                added.add(str(games_dir))
            
            return paths
        
        def resolve():
            start_time = time.time()
            # Hard deadline INSIDE the fuzzy search too: the old code only
            # checked the clock BETWEEN phases, so a single cold-cache disk
            # walk could blow past the whole budget and time out with
            # nothing — now the walk stops at the deadline and returns the
            # best candidate found so far.
            deadline_m = time.monotonic() + timeout
            try:
                parsed = parse_launcher_url(url)
                if not parsed:
                    logger.warning(f"Could not parse URL: {url}")
                    update_placeholder("")
                    self._emit_bg_status("failed")
                    _re_enable_buttons()
                    return
                
                if self._cancel_event.is_set():
                    update_placeholder(t('add_game.exe_search_cancelled'))
                    self._emit_bg_status("failed")
                    _re_enable_buttons()
                    return
                
                appid = get_appid_from_url(url)
                game_name = self._shortcut_name if self._shortcut_name else self._name_edit.text().strip()
                game_name = game_name if game_name else None
                
                search_paths = _build_search_paths()
                
                exe_path = None
                
                if game_name and time.time() - start_time < timeout and not self._cancel_event.is_set():
                    exe_path = find_executable_by_fuzzy_name(
                        game_name, search_paths,
                        deadline=deadline_m, cancel_event=self._cancel_event)

                if not exe_path and appid and time.time() - start_time < timeout and not self._cancel_event.is_set():
                    exe_path = find_executable_by_fuzzy_name(
                        appid, search_paths,
                        deadline=deadline_m, cancel_event=self._cancel_event)

                if not exe_path and self._shortcut_dir and time.time() - start_time < timeout and not self._cancel_event.is_set():
                    update_placeholder(t('add_game.exe_full_scan'))
                    focused = [Path(self._shortcut_dir)]
                    if game_name:
                        exe_path = find_executable_by_fuzzy_name(
                            game_name, focused,
                            deadline=deadline_m, cancel_event=self._cancel_event)
                    if not exe_path and appid:
                        exe_path = find_executable_by_fuzzy_name(
                            appid, focused,
                            deadline=deadline_m, cancel_event=self._cancel_event)
                
                if self._cancel_event.is_set():
                    update_placeholder(t('add_game.exe_search_cancelled'))
                    self._emit_bg_status("failed")
                    _re_enable_buttons()
                    return
                
                if time.time() - start_time >= timeout:
                    update_placeholder(t('add_game.exe_timed_out'))
                    self._emit_bg_status("failed")
                    _re_enable_buttons()
                    return
                
                if exe_path:
                    update_placeholder("")
                    self._emit_bg_status("done")
                    from PySide6.QtCore import QMetaObject, Qt, Q_ARG
                    QMetaObject.invokeMethod(
                        self._exe_edit, "setText",
                        Qt.ConnectionType.QueuedConnection,
                        Q_ARG(str, str(exe_path)),
                    )
                else:
                    update_placeholder(t('add_game.exe_not_found'))
                    self._emit_bg_status("failed")
            except Exception as e:
                logger.error(f"Async URL resolution failed: {e}")
                update_placeholder(f"Error: {str(e)[:30]}")
                self._emit_bg_status("failed")
            finally:
                _re_enable_buttons()
        
        threading.Thread(target=resolve, daemon=True).start()
    
    def _update_exe_version_label(self):
        """Read-only version readout beside Engine — just the version token
        itself (e.g. "v1.2.3"), not the title the version picker's own
        labels carry alongside it (core.save_detector.find_version_near vs.
        core.library.derive_exe_version_label). Hidden when nothing near
        the exe names a version at all.

        Checks more than just the immediate parent folder — the same
        nested-release shape derive_display_name accounts for
        ("Some Game Title v2.70b/Some/Game.exe" carries its version on the
        OUTER folder, not the one right next to the exe) applies here too;
        see find_version_near's own docstring.
        """
        if not hasattr(self, '_exe_version_lbl') or not hasattr(self, '_exe_edit'):
            return
        from core.library import manual_version
        exe_path = self._exe_edit.text().strip()
        detected = self._detected_version(exe_path)
        # (one typed for this exe; else one typed before any exe was set, which goes to the exe on Save)
        typed = manual_version(self._version_overrides, exe_path) or (
            manual_version(self._version_overrides, "") if exe_path else "")
        if not self._exe_version_lbl.hasFocus():
            self._exe_version_lbl.setText(typed or detected)
            self._exe_version_lbl.setCursorPosition(0)
        # Always shown, also with no version at all: that is when one is typed by hand.
        self._exe_version_lbl.setVisible(True)
        self._set_version_tooltip(typed, detected)
        self._fit_exe_version_width()

    @staticmethod
    def _detected_version(exe_path: str) -> str:
        """The version read off the folders and the exe's name, "" for none (or no exe)."""
        if not exe_path:
            return ""
        from core.save_detector import find_version_near
        return find_version_near(exe_path)

    def _set_version_tooltip(self, typed: str, detected: str) -> None:
        tip = t('add_game.exe_version_tooltip')
        if typed and detected and typed != detected:
            tip += "\n" + t('add_game.version_detected_hint', version=detected)
        self._exe_version_lbl.setToolTip(tip)

    def _on_version_edited(self, text: str) -> None:
        """Typed in the version chip: kept for the exe in the field now - a version the folders already
        carry, or nothing, is not kept (the one read stays, and follows a renamed folder)."""
        from core.library import _program_key
        exe_path = self._exe_edit.text().strip()
        # (with an exe set, one typed before it - which the chip was showing for it - is replaced too:
        # cleared or corrected here, it must not come back on Save)
        drop = {_program_key(exe_path), ""}
        self._version_overrides = {
            p: v for p, v in self._version_overrides.items() if _program_key(p) not in drop}
        typed = (text or "").strip()
        detected = self._detected_version(exe_path)
        if typed and typed != detected:
            self._version_overrides[exe_path] = typed
        self._set_version_tooltip(typed, detected)

    def _on_version_edit_finished(self) -> None:
        """Left the chip: emptied, it shows the version read again (or the placeholder, with none)."""
        if not self._exe_version_lbl.text().strip():
            self._exe_version_lbl.setText(self._detected_version(self._exe_edit.text().strip()))
        self._exe_version_lbl.setCursorPosition(0)

    def _staged_version_overrides(self, exe: str) -> dict:
        """What Save writes to GameEntry.version_overrides for a game whose exe is *exe*: one typed before any exe
        was set goes to it, and only the programs the game still tracks keep theirs (a version removed or
        split off takes its own along - see _create_split_entries)."""
        from core.library import _program_key, manual_version
        staged = dict(self._version_overrides)
        exe = (exe or "").strip()
        if exe:
            pending = manual_version(staged, "")
            if pending and not manual_version(staged, exe) and pending != self._detected_version(exe):
                staged[exe] = pending
        keep = {_program_key(exe)} if exe else {""}
        keep |= {_program_key(p) for p in self._exe_versions}
        return {p: v.strip() for p, v in staged.items()
                if isinstance(v, str) and v.strip() and _program_key(p) in keep}

    def _sync_exe_add_btn_label(self, exe_path: str):
        """Plain Browse vs "+"/track-another-version, and the ▾/⭐/🗑 version
        controls' own visibility — kept together since both answer the
        same question (is there anything staged to branch on right now?)
        and both need re-syncing anywhere the exe field's text changes
        without going through _on_exe_changed itself (see
        _populate_entry_fields, which blocks that signal on purpose for a
        plain load — image/engine re-detection would be wrong there, but
        these two are not optional side effects, they're just display)."""
        # Same condition _exe_plus_clicked itself branches on: nothing set
        # yet means the button is still plain Browse, not "+"/"track
        # another version" — matched here so the label never promises a
        # menu the click wouldn't actually show.
        if exe_path or self._can_merge():
            self._exe_add_btn.setText(t("add_game.exe_browse_plus"))
            self._exe_add_btn.setToolTip(t("add_game.exe_add_tooltip") if exe_path else t("add_game.exe_browse_tooltip"))
        else:
            self._exe_add_btn.setText(t("add_game.browse"))
            self._exe_add_btn.setToolTip(t("add_game.exe_browse_tooltip"))
        self._refresh_exe_version_controls()

    def _on_exe_changed(self):
        """Handle exe path text changes for auto image detection."""
        self._update_exe_version_label()
        self._icon_folder_timer.start()
        exe_path = self._exe_edit.text().strip()
        self._sync_exe_add_btn_label(exe_path)
        if exe_path and Path(exe_path).exists():
            self._detect_btn.setEnabled(True)
            self._auto_detect_image(exe_path)
            self._detect_engine_from_exe(exe_path)
        else:
            self._detect_btn.setEnabled(False)

    # ── Engine ───────────────────────────────────────────────────────────────

    def _on_engine_edited(self, _text: str):
        """Anything the user types here wins over later auto-detection."""
        self._engine_user_edited = True

    def _on_language_changed(self, _locale: str = ""):
        """Placeholder / labels follow the new locale; width follows them."""
        self._refresh_engine_locale()

    def _refresh_engine_locale(self):
        if not hasattr(self, "_engine_edit"):
            return
        self._exe_lbl.setText(t("add_game.exe_path"))
        if hasattr(self, "_language_lbl"):
            self._language_lbl.retranslate()
        self._engine_edit.setPlaceholderText(t("common.unknown"))
        self._engine_edit.setToolTip(t("add_game.engine_tooltip"))
        if hasattr(self, "_exe_version_lbl"):
            self._exe_version_lbl.setPlaceholderText(t("add_game.version_placeholder"))
            self._update_exe_version_label()
        # Empty field → width tracks Unknown/Sconosciuto; filled → engine name.
        self._fit_engine_width()

    def _fit_engine_width(self, _text: str = ""):
        """Width follows the visible string: engine text, or placeholder if empty.

        Runs once immediately and once deferred so a post-layout / post-locale
        font polish cannot leave the field sized for the previous string.
        Skip the defer while still hidden — ``show_settled`` polishes before
        the first visible frame (a deferred tick after show() was a one-frame
        layout flash of the dialog 'generating').
        """
        self._apply_engine_width()
        if not self.isVisible():
            return
        if not self._engine_fit_deferred:
            self._engine_fit_deferred = True
            QTimer.singleShot(0, self._fit_engine_width_deferred)

    def _fit_engine_width_deferred(self):
        self._engine_fit_deferred = False
        self._apply_engine_width()

    def _apply_engine_width(self):
        if not hasattr(self, "_engine_edit"):
            return
        fm = self._engine_edit.fontMetrics()
        raw = self._engine_edit.text().strip()
        placeholder = self._engine_edit.placeholderText() or "?"
        sample = raw or placeholder
        text_w = max(fm.horizontalAdvance(sample), fm.boundingRect(sample).width())
        # padding 8×2 + border 1×2 + slack for bold glyphs / focus frame.
        chrome = 8 + 8 + 1 + 1 + 14
        self._engine_edit.setFixedWidth(min(max(text_w + chrome, 48), 280))
        # setText leaves the cursor at the end; keep the start of the name
        # visible if the field was briefly too narrow.
        if not self._engine_edit.hasFocus():
            self._engine_edit.setCursorPosition(0)

    def _fit_exe_version_width(self):
        """Same idea as _fit_engine_width, for the read-only version readout
        beside it — width follows the version string's own length rather
        than sitting at one fixed width regardless of "v1" vs "v12.3.45b"."""
        self._apply_exe_version_width()
        if not self.isVisible():
            return
        if not getattr(self, "_exe_version_fit_deferred", False):
            self._exe_version_fit_deferred = True
            QTimer.singleShot(0, self._fit_exe_version_width_deferred)

    def _fit_exe_version_width_deferred(self):
        self._exe_version_fit_deferred = False
        self._apply_exe_version_width()

    def _apply_exe_version_width(self):
        if not hasattr(self, "_exe_version_lbl"):
            return
        fm = self._exe_version_lbl.fontMetrics()
        # (empty: the placeholder that invites one is what shows)
        text = self._exe_version_lbl.text() or self._exe_version_lbl.placeholderText() or "v0"
        text_w = max(fm.horizontalAdvance(text), fm.boundingRect(text).width())
        # Same chrome allowance as _apply_engine_width; a lower floor since a
        # bare version token ("v2") is shorter than any engine name.
        chrome = 8 + 8 + 1 + 1 + 10
        self._exe_version_lbl.setFixedWidth(min(max(text_w + chrome, 36), 160))

    def _set_engine(self, engine: str, from_user: bool = False):
        """Show *engine* in the compact field, by label when it is a known one."""
        from core.engines.game_engine import engine_display
        text = engine_display(engine) if engine else ""
        self._engine_edit.blockSignals(True)
        self._engine_edit.setText(text)
        self._engine_edit.setCursorPosition(0)
        self._engine_edit.blockSignals(False)
        self._fit_engine_width()
        if from_user:
            self._engine_user_edited = True

    def _detect_engine_from_exe(self, exe_path: str):
        """Fill the engine field from the executable, unless it was typed in."""
        if self._engine_user_edited:
            return
        try:
            from core.engines.game_engine import detect_engine
            self._set_engine(detect_engine(exe_path=exe_path) or "")
        except Exception as e:
            logger.debug(f"Engine detection failed for {exe_path!r}: {e}")

    def _engine_value(self) -> str:
        """What to store: the engine id for a known one, else the typed text.

        Empty / "Unknown" is stored as empty, so a later detection run (a game
        moved, an executable finally pointed at) can still fill it in.
        """
        typed = self._engine_edit.text().strip()
        if not typed or typed == t("common.unknown"):
            return ""
        # Typed text that happens to name a known engine is stored as its id,
        # so the sidebar filter groups it with the detected ones.
        from core.engines.game_engine import known_engines, label as engine_label
        for eng in known_engines():
            if typed.casefold() in (eng.casefold(), engine_label(eng).casefold()):
                return eng
        return typed

    # ── Reviews ──────────────────────────────────────────────────────────────

    def _update_reviews_btn(self):
        from core.library import reviews_display_count
        count = reviews_display_count(self._reviews)
        self._reviews_btn.setText(
            t("reviews.button_n", count=count) if count
            else t("reviews.button"))
        # Lock after text so “Recensioni (n)” is never clipped horizontally.
        hint_w = self._reviews_btn.sizeHint().width()
        lock_min_size(self._reviews_btn, max(hint_w, scaled(100, self, min_px=88)))

    def _open_reviews(self):
        from ui.dialogs.reviews_dialog import ReviewsDialog
        dlg = ReviewsDialog(self._name_edit.text().strip(),
                            self._reviews, self)
        if dlg.exec():
            self._reviews = dlg.reviews()
            self._update_reviews_btn()

    def _get_missing_fields(self) -> list[str]:
        """Return list of human-readable field names that are still empty."""
        missing = []
        if not self._developer_edit.text().strip():
            missing.append(t('add_game.developer'))
        if not self._year_edit.text().strip():
            missing.append(t('add_game.year'))
        if not self._store_urls:
            missing.append(t('add_game.store_url'))
        if not self._desc_edit.toPlainText().strip():
            missing.append(t('library.description'))
        if not getattr(self, '_image_path', None):
            missing.append(t('add_game.image'))
        return missing

    def _stored_file_for_url(self, url: str) -> "str | None":
        """The file this game already holds for the picture at *url*, or None.

        Looked up without touching the network, by the URL as this session
        stored it — the URL asked for and the one the /thumb/ rewrite really
        fetched. By URL only: a file NAME is not enough to call two pictures the
        same (``header.jpg`` and ``cover.jpg`` recur across unrelated images), and
        a cover taken for one that merely shares a name is worse than a repeat
        download.
        """
        if not url:
            return None
        from core.net import image_fetch_request
        keys = [url]
        try:
            resolved = image_fetch_request(url)[1]
            if resolved not in keys:
                keys.append(resolved)
        except Exception:
            pass
        for k in keys:
            p = self._image_url_cache.get(k)
            if p and Path(p).is_file():
                for other in keys:
                    self._image_url_cache.setdefault(other, p)
                return p
        return None

    def _icon_dir_path(self) -> Path:
        """This game's folder in the icon cache — only its path, nothing made.

        Named the way the library names it (get_install_folder_name), so what
        goes in here is what the carousel finds again on the next open."""
        exe_path = self._exe_edit.text().strip() if hasattr(self, '_exe_edit') else ""
        game_name = self._name_edit.text().strip() or "unknown"
        game_id = self._editing_entry.id if self._editing_entry else ""
        game_folder = get_install_folder_name(exe_path, game_name, game_id, self._editing_entry.computed_folder_name if self._editing_entry else None)
        return _ICON_CACHE_DIR / game_folder

    def _icon_dest_dir(self) -> Path:
        """This game's folder in the icon cache, created and tracked."""
        _ICON_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        game_icon_dir = self._icon_dir_path()
        game_icon_dir.mkdir(parents=True, exist_ok=True)
        self._created_icon_dirs.add(game_icon_dir)
        return game_icon_dir

    @staticmethod
    def _cache_stem(url: str) -> str:
        """The file name (without extension) a picture from *url* is saved under."""
        return picture_stem(url)

    def _known_image_stems(self) -> set:
        """The pictures this game already has, as the file names (lower case, no
        extension) their URLs are saved under — worked out WITHOUT downloading
        anything. What counts as already there: this session's downloads, the
        carousel, and whatever an earlier session left in the game's cache
        folder. A name that was made unique with a suffix counts under both."""
        import re as _re
        paths = [str(p) for p in (getattr(self, '_detected_images', None) or [])]
        try:
            folder = self._icon_dir_path()
            if folder.is_dir():
                paths += [str(f) for f in folder.iterdir() if f.is_file()]
        except OSError:
            pass
        stems = {self._cache_stem(u).lower() for u in self._image_url_cache}
        for p in paths:
            stem = Path(p).stem.lower()
            stems.add(stem)
            m = _re.match(r'^(.*)_[0-9a-f]{8}$', stem)
            if m:
                stems.add(m.group(1))
        return stems

    # ── More pictures (screenshots) ──────────────────────────────────────────

    def _attach_extra_image(self, path: str):
        """Add *path* to the carousel WITHOUT selecting it.

        Save writes the picture on show as the game's cover, so anything that
        moved the selection here would turn the last screenshot into the cover.
        Only when there is no picture at all does the first one become it —
        a game needs one."""
        if not self._detected_images and not self._image_path:
            self._set_web_image(path)
            return
        if self._image_path and self._image_path not in self._detected_images:
            self._detected_images.insert(0, self._image_path)
            self._current_image_idx = 0
        if path not in self._detected_images:
            self._detected_images.append(path)
        self._update_nav_buttons()

    def _start_extra_images(self, urls, covers=()) -> None:
        """Fetch the ticked pictures off the GUI thread and add each to the
        carousel as it arrives. A few at a time: a store lists a dozen, each a
        few hundred KB, and downloading them on the GUI thread would freeze it
        for as long as that takes.

        *covers* are the ones ticked as pictures of the game (the chips), *urls*
        the screenshots. A cover is also put on show when it arrives, the later
        in the list the better, unless the person has chosen another picture
        meanwhile (see _land_picture); a screenshot only joins the carousel."""
        covers = [u for u in dict.fromkeys(covers or []) if u]
        urls = [u for u in dict.fromkeys(urls or []) if u and u not in covers]
        jobs = [(u, rank) for rank, u in enumerate(covers)] + [(u, -1) for u in urls]
        if not self._extra_pending:
            self._cover_seen, self._cover_rank = self._image_path, -1
        # What this session already stored is only added to the carousel — not
        # fetched again to be found identical and deleted.
        remaining = []
        for u, rank in jobs:
            stored = self._stored_file_for_url(u)
            if stored:
                logger.info(f"Picture already stored, not downloaded again: {stored}")
                self._land_picture(rank, stored)
            else:
                remaining.append((u, rank))
        if not remaining:
            return
        # Chosen NOW: a name edited while they download must not scatter them
        # across two folders.
        dest = self._icon_dest_dir()
        logger.info(f"Pictures: downloading {len(remaining)} into {dest.name!r}")
        if self._pictures is None:
            self._pictures = PictureBatch()
            self._pictures.picture_done.connect(self._on_picture_done)
        self._pictures.add(remaining, dest, same_as=self._detected_images)
        self._extra_total += len(remaining)
        self._bg_work_kind = "images"
        self._emit_bg_status("running")
        self._show_extra_progress()

    @property
    def _extra_pending(self) -> int:
        """Pictures asked for and not in yet."""
        return self._pictures.pending if self._pictures is not None else 0

    def _cancel_pictures(self) -> None:
        """Stop fetching: what has not come in is dropped, and so is the count."""
        if self._pictures is not None:
            self._pictures.cancel()
        self._extra_total = self._extra_failed = 0

    def _follow_icon_folder(self, folder: "Path | None" = None) -> None:
        """Bring this dialog's pictures to the game's cache folder when it is not
        the one they were written to.

        A NEW game's folder is named after what is typed in the name and exe
        fields, so renaming it while pictures download changes it. What already came
        in is moved to the new folder, and what comes next is written there (the
        batch reads its destination per picture). An edit keeps its folder until
        Save, which moves it whole (migrate_icon_cache): nothing to follow before
        then. *folder* is where the game ends up for good, when Save knows better
        than the fields do (a title already taken is numbered apart)."""
        batch = self._pictures
        if batch is None or batch.dest is None or self._force_close:
            return
        old, new = batch.dest, folder or self._icon_dir_path()
        if new == old:
            return
        new.mkdir(parents=True, exist_ok=True)
        self._created_icon_dirs.add(new)
        batch.redirect(new)
        # Only what this batch brought in: the old folder may be another game's.
        moved: dict[str, str] = {}
        for path in list(self._image_path_to_url):
            src = Path(path)
            if src.parent != old or not src.is_file():
                continue
            try:
                moved[path] = str(move_picture_into(src, new))
            except OSError:
                logger.exception(f"Picture could not follow the game to {new.name!r}: {path}")
        logger.info(f"Pictures now go to {new.name!r} (was {old.name!r}); "
                    f"{len(moved)} already in were moved")
        if not moved:
            return

        def remap(p):
            return moved.get(p, p)

        self._detected_images = list(dict.fromkeys(remap(p) for p in self._detected_images))
        self._image_url_cache = {u: remap(p) for u, p in self._image_url_cache.items()}
        self._image_path_to_url = {remap(p): u for p, u in self._image_path_to_url.items()}
        self._session_new_files = {remap(p) for p in self._session_new_files}
        self._cover_seen = remap(self._cover_seen)
        if self._image_path in moved:
            self._image_path = moved[self._image_path]
            self._update_image_preview(self._image_path)
        if self._image_path in self._detected_images:
            self._current_image_idx = self._detected_images.index(self._image_path)
        self._update_nav_buttons()

    def _land_picture(self, rank: int, path: str) -> None:
        """Add the picture stored at *path* to the carousel, and keep track of the
        cover.

        Pictures arrive in whatever order the network gives them. A cover (rank >= 0,
        its place among the ticked ones) is put on show if it ranks after any that
        already was, so the last one ticked is the one left on show - and only while
        what is on show is still what the batch put there: another picked by hand
        (the arrows, Browse, the trash) is not taken away from the person. A
        screenshot (rank -1) only joins the carousel."""
        follows = self._image_path == self._cover_seen
        select = follows and rank > self._cover_rank
        if select:
            self._set_web_image(path)
            self._cover_rank = rank
        else:
            self._attach_extra_image(path)
        if follows:
            self._cover_seen = self._image_path

    def _show_extra_progress(self):
        done = self._extra_total - self._extra_pending
        self._status_lbl.setText(
            t('add_game.images_downloading', done=done, total=self._extra_total))
        self._status_lbl.setStyleSheet(
            f"color:{palette('accent')};font-size:{scaled(12, self)}px;")

    def _on_picture_done(self, rank: int, url: str, path: str, created: bool):
        stored = False
        if path:
            try:
                if created:
                    self._session_new_files.add(path)
                self._image_url_cache[url] = path
                self._image_path_to_url[path] = url
                self._land_picture(rank, path)
                stored = True
            except Exception:
                logger.exception(f"Picture could not be added to the carousel: {url!r}")
        if not stored:
            self._extra_failed += 1
            logger.warning(f"Picture not added: {url!r}"
                           f"{'' if path else ' (nothing was downloaded)'}")
        else:
            logger.info(f"Picture added: {url!r}")
        if self._extra_pending:
            self._show_extra_progress()
            return
        total, failed = self._extra_total, self._extra_failed
        self._extra_total = self._extra_failed = 0
        missing = self._get_missing_fields()
        if failed:
            self._status_lbl.setText(
                t('add_game.images_some_failed', failed=failed, total=total))
            self._status_lbl.setStyleSheet(
                f"color:{palette('warning')};font-size:{scaled(12, self)}px;")
        elif missing:
            self._status_lbl.setText(
                t('add_game.fields_still_missing', fields=", ".join(missing)))
            self._status_lbl.setStyleSheet(
                f"color:{palette('warning')};font-size:{scaled(12, self)}px;")
        else:
            self._status_lbl.setText(t('add_game.data_saved'))
            self._status_lbl.setStyleSheet(
                f"color:{palette('accent')};font-size:{scaled(12, self)}px;")
        self._emit_bg_status("done")
        if not self._exe_resolve_active and not self._web_search_active \
                and not self._detection_in_progress:
            try:
                self.background_idle.emit()
            except RuntimeError:
                pass

    def _detach_pictures(self, entry) -> None:
        """Save does not wait for pictures: those still coming carry on without this
        dialog, into the game that was just stored (see LatePictures). Cancel is the
        way to drop them - before Save."""
        batch = self._pictures
        if batch is None or not batch.pending:
            return
        self._pictures = None
        batch.picture_done.disconnect(self._on_picture_done)
        late = LatePictures(
            batch, entry, cover_rank=self._cover_rank,
            follows_cover=self._image_path == self._cover_seen)
        logger.info(f"Saved {entry.name!r} with {late.total} picture(s) still coming - "
                    "they go on into the game")
        self.pictures_detached.emit(late)

    def _set_web_image(self, image_path: str):
        """Set the downloaded web image - adds to existing detected images."""
        self._image_path = image_path
        # Add to existing detected images (don't replace)
        if not hasattr(self, '_detected_images') or not self._detected_images:
            self._detected_images = [image_path]
            self._current_image_idx = 0
        elif image_path not in self._detected_images:
            self._detected_images.append(image_path)
            self._current_image_idx = len(self._detected_images) - 1
        else:
            self._current_image_idx = self._detected_images.index(image_path)

        self._update_image_preview(image_path)
        self._update_nav_buttons()

    @staticmethod
    def _clean_tag(text: str) -> str:
        """Normalize a tag coming from web APIs: HTML entities (&#039; → ')
        decoded, surrounding whitespace stripped."""
        import html
        return html.unescape(text or "").strip()

    @classmethod
    def _split_tag_text(cls, values) -> list[str]:
        """Normalize free-form tag text into a clean tag list.

        *values* is a string or an iterable of strings; each is split on
        commas (whitespace around the comma is irrelevant — "avventura ,
        azione" is two tags, never one), cleaned via _clean_tag and deduped
        case-insensitively, preserving order and the first-seen casing.
        Single entry point for every tag ingress (typed input, saved
        entries, web genres), so no path can let a comma-joined blob
        through as one tag."""
        from core.library import tag_merge_key
        if isinstance(values, str):
            values = [values]
        seen: set[str] = set()
        out: list[str] = []
        for v in values or []:
            for piece in str(v).split(','):
                ct = cls._clean_tag(piece)
                if ct and tag_merge_key(ct) not in seen:
                    seen.add(tag_merge_key(ct))
                    out.append(ct)
        return out

    def _set_languages(self, languages) -> None:
        """Stage the game's languages and show them on the read-only badge."""
        from core.library import normalize_languages
        self._languages = normalize_languages(languages)
        self._language_lbl.set_languages(self._languages)

    def _on_languages_removed(self, languages) -> None:
        """A bin on the language badge dropped some, or a language was added by hand. Staged like
        every other field here: Save writes it, Cancel leaves the game as it was."""
        self._languages = list(languages)

    def _apply_web_languages(self, languages) -> None:
        """Languages picked in the merge dialog join what the game already
        has — additive, like tags; a web fetch never takes one away."""
        if not languages:
            return
        self._set_languages(list(self._languages) + list(languages))

    def _apply_web_tags(self, genres: list[str]):
        """Apply genres as tags from web search."""
        if not genres:
            return

        if not hasattr(self, '_tags'):
            self._tags = []

        from core.library import tag_merge_key
        _existing = {tag_merge_key(x) for x in self._tags}
        # Web genres join the catalog's established spelling too (see the
        # same canonicalization in _add_tag_from_input).
        try:
            _canon = {tag_merge_key(p): p for p in self._known_tags_pool()}
        except Exception:
            _canon = {}
        # Every genre the source returned — each source module already caps
        # its own list sensibly (VNDB 16, webscrape 8-16, Steam uncapped).
        # A further [:5] slice here used to silently cut off the rest, not
        # just on first import but on EVERY later re-search too (the slice
        # runs before the dedup check, so tags past position 5 could never
        # be added no matter how many times this ran) — the tags beyond the
        # cut kept reappearing as "new" in the search preview forever, since
        # they genuinely never got saved.
        for genre in self._split_tag_text(genres):
            genre = _canon.get(tag_merge_key(genre), genre)
            if tag_merge_key(genre) not in _existing:
                _existing.add(tag_merge_key(genre))
                self._tags.append(genre)
        
        if hasattr(self, '_rebuild_tag_chips'):
            self._rebuild_tag_chips()
        
        logger.debug(f"Applied web search tags: {genres}")

    def _auto_detect_image(self, exe_path: str):
        """Auto-detect ALL game images when exe is selected, enabling navigation."""
        try:
            # Only auto-detect if no image is already set by user
            if hasattr(self, '_image_path') and self._image_path:
                logger.debug(f"Image already set, skipping auto-detection: {self._image_path}")
                return

            from core.library import GameEntry
            from ui.widgets.game_items import _find_all_game_images

            # Use the game name from the name field if available
            from core.save_detector import derive_display_name
            game_name = self._name_edit.text().strip() or derive_display_name(exe_path)

            temp_entry = GameEntry(
                id="temp",
                name=game_name,
                exe_path=exe_path,
                save_paths=[],
                auto_added=True
            )

            # Compress any legacy uncompressed images in the cache folder
            game_id = self._editing_entry.id if self._editing_entry else ""
            cfn = self._editing_entry.computed_folder_name if self._editing_entry else None
            _gf = get_install_folder_name(exe_path, game_name, game_id, cfn)
            _ensure_cache_compressed(_ICON_CACHE_DIR / _gf)

            all_images = _find_all_game_images(temp_entry)
            if all_images:
                # Only update if we don't already have a selected image
                if not self._image_path:
                    self._detected_images = all_images
                    self._current_image_idx = 0
                    self._image_path = all_images[0]
                else:
                    # Merge with existing, avoid duplicates
                    for img in all_images:
                        if img not in self._detected_images:
                            self._detected_images.append(img)
                self._update_image_preview(self._image_path)
                self._update_nav_buttons()
                logger.info(f"Auto-detected {len(all_images)} game image(s): {[Path(p).name for p in all_images]}")
            else:
                if not self._detected_images:
                    self._current_image_idx = -1
                    self._update_nav_buttons()
        except Exception as e:
            logger.debug(f"Auto image detection failed: {e}")

    def _browse_save(self):
        from ui.widgets.file_pickers import pick_save_path_entry
        path = pick_save_path_entry(self, t('add_game.select_save_folder'))
        if path:
            self._add_path_with_validation(path)


    def _add_manual_path(self):
        p = self._manual_path.text().strip()
        if p:
            self._add_path_with_validation(p)
            self._manual_path.clear()

    # ── Path list management ──────────────────────────────────────────────────

    def _build_path_section_header(self, label_text: str, section: str,
                                    object_name: str) -> tuple:
        """A plain section label — "Your save folders" / "Auto-detected".

        Selecting/deselecting is per SAVE PATH, not per section: each
        PathRow's own FileListWidget has its own select-all/clear-all (see
        FileListWidget._select_all_btn) for the files under THAT path,
        which is the group size that control actually belongs to. Returns
        (label, row_widget) — callers show/hide the ROW, kept as a widget
        for that reason alone; *section* is unused now but kept in the
        signature so both call sites don't need to change.
        """
        row = QWidget()
        lay = QHBoxLayout(row)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)
        lbl = QLabel(label_text)
        lbl.setObjectName(object_name)
        lay.addWidget(lbl, 1)
        return lbl, row

    def _add_path_with_validation(self, path_str: str):
        """Validate a manually-added path and warn if it looks suspicious."""
        from core.save_detector import validate_save_path
        result = validate_save_path(path_str)
        if not result.ok:
            reply = question_window_modal(
                self, t('add_game.path_warning'),
                t('add_game.add_anyway_question', warning=result.warning),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return
        self._add_path(path_str)

    def _add_path(self, path_str: str, detected: bool = False, duplicate: bool = False):
        """Add a save path row. detected=True places it in the detected section; duplicate=True (a detected path
        that is the second copy of saves already proposed or listed) in the duplicate section, unticked."""
        if path_str in self._save_paths:
            return
        # A row deleted earlier in THIS session must not be resurrected by a
        # re-run of auto-detect (same rule the confirmation panel applies in
        # add_paths). Manual add / Browse / an explicit restore still get
        # through: those are the user asking for the path back.
        if detected and path_str in self._removed_paths:
            return
        self._save_paths.append(path_str)
        self._paths_empty_lbl.setVisible(False)

        game_id = self._editing_entry.id if self._editing_entry else ""
        row = PathRow(path_str, game_id=game_id)
        if self._editing_entry and path_str in (self._editing_entry.excluded_save_paths or []):
            row.set_checked(False)
        if duplicate:
            row.set_checked(False)      # the same saves as another row: on the list, not backed up unless ticked
        row.remove_requested.connect(self._remove_path)
        row.checkbox.toggled.connect(lambda _=False: self._refresh_switch_notes())
        row.setProperty("detected", detected)
        row.setProperty("duplicate", duplicate)

        # Manual paths go before the separator; detected go after it, and the duplicates after those
        sep_idx = self._paths_layout.indexOf(self._detected_sep)
        if duplicate:
            insert_at = self._paths_layout.count() - 1          # before the stretch (last item)
        elif detected:
            insert_at = self._paths_layout.indexOf(self._dup_hdr_row)
        else:
            # Insert before the separator
            insert_at = sep_idx if sep_idx >= 0 else self._paths_layout.count() - 1

        self._paths_layout.insertWidget(insert_at, row)
        self._refresh_path_sections()
        # Recompute net sizes for all rows (exclude child-paths from parent sizes)
        self._refresh_path_sizes()

    def _refresh_path_sizes(self):
        """Update size labels for all PathRows, excluding files in child paths."""
        all_paths = list(self._save_paths)
        for i in range(self._paths_layout.count()):
            item = self._paths_layout.itemAt(i)
            w = item.widget() if item else None
            if not isinstance(w, PathRow):
                continue
            parent_path = Path(w._path)
            # Find sibling paths that are strict sub-paths of this one
            excluded = set()
            for other in all_paths:
                if other == w._path:
                    continue
                try:
                    other_p = Path(other)
                    other_p.relative_to(parent_path)  # raises if not child
                    excluded.add(other)
                except ValueError:
                    pass
            w.set_excluded_subdirs(excluded)

    def _remove_path(self, path_str: str):
        if path_str in self._save_paths:
            self._save_paths.remove(path_str)
        # Deleting a row here is the same act as the trash icon in the save
        # confirmation panel: the path must stop being proposed by future
        # scans. Recorded now, persisted to the ignored-paths store on Save
        # (see _persist_removed_paths) — so it lands in both "Ignored paths"
        # here and "Excluded save paths" in Settings.
        if path_str not in self._removed_paths:
            self._removed_paths.append(path_str)
        self._refresh_ignored_paths_count()
        # Find and remove the PathRow widget
        for i in range(self._paths_layout.count()):
            item = self._paths_layout.itemAt(i)
            w = item.widget() if item else None
            if isinstance(w, PathRow) and w._path == path_str:
                self._paths_layout.removeWidget(w)
                w.deleteLater()
                break
        self._refresh_path_sections()
        if not self._save_paths:
            self._paths_empty_lbl.setVisible(True)

    def _refresh_path_sections(self) -> None:
        """Show the section markers the rows on screen call for: the separator only between your own folders and
        what was found, the "detected" heading only above detected rows, the "duplicate" heading only above copies."""
        rows = [w for w in (self._paths_layout.itemAt(i).widget() if self._paths_layout.itemAt(i) else None
                            for i in range(self._paths_layout.count())) if isinstance(w, PathRow)]
        has_manual = any(not r.property("detected") for r in rows)
        has_detected = any(r.property("detected") and not r.property("duplicate") for r in rows)
        has_dup = any(r.property("duplicate") for r in rows)
        self._detected_sep.setVisible(has_manual and (has_detected or has_dup))
        self._detected_hdr_row.setVisible(has_detected)
        self._dup_hdr_row.setVisible(has_dup)

    # ── Auto-detect ───────────────────────────────────────────────────────────

    def _start_detect(self, general_scan: bool = False):
        if self._detection_in_progress:
            return
        # One bg op per card — do not race URL→exe or web search.
        if self._exe_resolve_active or self._web_search_active:
            return
        from core.save_detector import reset_cancel
        reset_cancel()
        name = self._name_edit.text().strip()
        exe  = self._exe_edit.text().strip()
        if not name and not exe:
            return
        from core.resolvers import is_launcher_url
        if exe and is_launcher_url(exe):
            return
        self._detection_in_progress = True
        self._bg_work_kind = "detect"
        self._emit_bg_status("running")
        self._detect_btn.setText(t("add_game.detecting"))
        if hasattr(self, "_search_progress"):
            self._search_progress.setVisible(True)
        self._sync_bg_action_gates()

        if self._detect_worker and self._detect_worker.isRunning():
            try:
                self._detect_worker.found.disconnect(self._on_detected)
            except RuntimeError:
                pass
            self._detect_worker.stop()
            self._detect_worker.wait(1500)

        tracked_snapshot = {}
        try:
            from core.monitor import get_monitor
            monitor = get_monitor()
            if monitor:
                tracked_snapshot = monitor.get_tracked_snapshot()
        except Exception:
            pass
        appid = ""
        if hasattr(self, '_appid_edit') and self._appid_edit.text():
            appid = self._appid_edit.text().strip()
        from core.save_detector import derive_display_name
        self._detect_worker = DetectWorker(name or derive_display_name(exe), exe, general_scan, tracked_snapshot=tracked_snapshot, appid=appid)
        self._detect_worker.found.connect(self._on_detected)
        self._detect_worker.start()

    def _start_extended_detect(self):
        """Re-run detection with broad filesystem scan enabled."""
        self._start_detect(general_scan=True)

    def _on_detected(self, paths: list[str], is_live_tracking: bool = False):
        self._detection_in_progress = False
        self._detect_btn.setText(t("add_game.detect"))
        if hasattr(self, "_search_progress") and not self._web_search_active:
            self._search_progress.setVisible(False)
        self._sync_bg_action_gates()
        # Extended scan is offered after a finished detect, unless another
        # bg op took over the card in the meantime.
        if not self._has_shelvable_work():
            self._extended_scan_btn.setEnabled(True)

        # Store the live tracking info for status display
        self._is_live_tracking = is_live_tracking
        self._detection_method = "live_tracking" if is_live_tracking else "filesystem"
        
        # What the user excluded (Settings > excluded paths, and what they trashed from this
        # list a moment ago) is not proposed again - whichever scan found it. The detector
        # applies this itself for a game already in the library; a game being added, or one
        # whose executable was just changed, is only known here.
        from core.save_detector import drop_excluded_paths
        gid = self._editing_entry.id if self._editing_entry else ""
        paths = drop_excluded_paths(paths, gid, extra_excluded=self._pending_removed_paths())

        # The second copy of the same saves (Ren'Py writes them beside the game AND in its own data folder) is
        # shown too, under its own heading and unticked: on the game's list afterwards, so a scan does not
        # offer it again as something new, and still there to tick if the backup should move to it.
        from core.save_twins import split_twin_copies
        paths, duplicates = split_twin_copies(paths, listed=self._save_paths)

        # Path-normalized membership: a detected path differing only by
        # case/trailing separator from an already-listed one is a duplicate,
        # not a new row.
        def _norm(p: str) -> str:
            return os.path.normcase(os.path.normpath(p))
        existing = {_norm(x) for x in self._save_paths}

        added = 0
        for p in paths:
            if _norm(p) not in existing:
                self._add_path(p, detected=True)   # below separator
                existing.add(_norm(p))
                added += 1
        for p in duplicates:
            if _norm(p) not in existing:
                self._add_path(p, detected=True, duplicate=True)
                existing.add(_norm(p))

        if added:
            if is_live_tracking:
                status_msg = t('add_game.paths_detected', count=added)
                style = f"color:{palette('info')};font-size:{scaled(11, self)}px;"  # Blue for live tracking
            elif getattr(self._detect_worker, '_general_scan', False):
                status_msg = t('add_game.paths_found_general', count=added)
                style = f"color:{palette('warning')};font-size:{scaled(11, self)}px;"  # Orange for general scan
            else:
                status_msg = t('add_game.paths_detected', count=added)
                style = f"color:{palette('success')};font-size:{scaled(11, self)}px;"  # Green for filesystem scan

            self._status_lbl.setText(status_msg)
            self._status_lbl.setStyleSheet(style)
            self._emit_bg_status("done")

            # If we found paths via live tracking, we can be more confident
            if is_live_tracking and added > 0:
                self._auto_select_detected_paths()
        elif paths or duplicates:
            # Detection DID find the save location — it just matches what is
            # already listed. That's a confirmation, not a failure.
            self._status_lbl.setText(t("add_game.paths_already_saved"))
            fs = scaled(12, self)
            self._status_lbl.setStyleSheet(f"color:{palette('success')};font-size:{fs}px;")
            self._emit_bg_status("done")
        else:
            self._status_lbl.setText(t("add_game.not_detected"))
            fs = scaled(12, self)
            self._status_lbl.setStyleSheet(f"color:{palette('warning')};font-size:{fs}px;")
            self._emit_bg_status("failed")

        if not self._exe_resolve_active and not self._web_search_active:
            try:
                self.background_idle.emit()
            except RuntimeError:
                pass

    def _auto_select_detected_paths(self):
        """Auto-select paths that were found via live tracking since they're 100% accurate"""
        # Auto-check all detected paths since they're 100% accurate via live tracking
        for i in range(self._paths_layout.count()):
            item = self._paths_layout.itemAt(i)
            widget = item.widget() if item else None
            if isinstance(widget, PathRow) and widget.property("detected") and not widget.property("duplicate"):
                # This is a detected path - check it (should already be checked by default)
                widget.set_checked(True)
                logger.info(f"Auto-selected live tracking path: {widget.get_path()}")
        
        # Update status to indicate auto-selection
        if hasattr(self, '_status_lbl'):
            current_text = self._status_lbl.text()
            if "100% accurate" in current_text:
                self._status_lbl.setText(current_text + " (auto-selected)")
                logger.info("Live tracking paths auto-selected due to 100% accuracy")

    @staticmethod
    def _details_snapshot(entry) -> tuple:
        """The parts of a library entry that describe the game rather than its saves - what
        an edit can change without a backup being involved."""
        return (entry.description or "", entry.category or "", tuple(entry.tags or ()),
                tuple(entry.languages or ()), entry.developer or "", entry.release_year or "",
                entry.store_url or "", entry.engine or "",
                tuple(sorted(str(sorted(r.items())) for r in (entry.reviews or []))))

    @staticmethod
    def _file_exclusions_snapshot(game_id: str) -> dict:
        """The files unticked for *game_id*, as {save path: sorted names}, to
        compare before and after an edit."""
        try:
            from core.config_manager import get_config as _gc
            raw = (_gc().get("auto_scan_excluded_files", {}) or {}).get(game_id) or {}
            return {str(k): sorted(v or []) for k, v in raw.items()}
        except Exception:
            return {}

    def _save_file_exclusions(self, game_id: str):
        """Persist per-path file exclusions from all PathRow file browsers to config."""
        from core.config_manager import get_config as _gc
        _cfg = _gc()
        excluded_files: dict[str, list[str]] = {}
        for i in range(self._paths_layout.count()):
            item = self._paths_layout.itemAt(i)
            w = item.widget() if item else None
            if not isinstance(w, PathRow):
                continue
            exc = w.file_list.get_excluded_files() if w.file_list else set()
            if exc:
                excluded_files[w._path] = sorted(exc)
        if excluded_files:
            all_excl = dict(_cfg.get("auto_scan_excluded_files", {}))
            if game_id not in all_excl:
                all_excl[game_id] = {}
            for path_key, files in excluded_files.items():
                existing = set(all_excl[game_id].get(path_key, []))
                all_excl[game_id][path_key] = sorted(existing | set(files))
            _cfg.set("auto_scan_excluded_files", all_excl)

    def _prune_stale_icon_dirs(self, keep_dir: "Path", *also_keep: "Path"):
        """On save, remove session-created icon-cache folders EXCEPT *keep_dir*
        (the final game's folder) and *also_keep* — folders created under
        earlier names during a web-search rename would otherwise be orphaned.
        Only touches folders directly under the icon cache root; a kept folder
        is never removed."""
        import shutil
        keep = {keep_dir, *also_keep}
        for _stale_dir in list(self._created_icon_dirs):
            try:
                if (_stale_dir not in keep
                        and _stale_dir.exists()
                        and _stale_dir.is_dir()
                        and _stale_dir.parent == _ICON_CACHE_DIR):
                    shutil.rmtree(_stale_dir, ignore_errors=True)
                    logger.debug(f"Removed stale icon dir at save: {_stale_dir.name}")
            except Exception as _se:
                logger.debug(f"Could not remove stale icon dir {_stale_dir}: {_se}")
        self._created_icon_dirs.clear()

    def _cleanup_session_icon_dirs(self):
        """Discard icon-cache material created during this (unsaved) session.

        - New game: the whole tracked folder is temp — remove it (this is what
          deletes the "Unknown" folder created before a name was typed).
        - Editing: session downloads are temp — the files this session wrote,
          and nothing that was already in the folder.
        """
        for icon_dir in self._created_icon_dirs:
            if not icon_dir.exists():
                continue
            if self._editing_entry:
                # No baseline captured (_capture_session_initial_image was
                # never reached — e.g. a future entry point skips it again)
                # → we genuinely don't know what to keep. Do nothing rather
                # than guess: comparing every file against a bare None used
                # to match nothing and delete the WHOLE folder, original
                # icon included, instead of just this session's downloads.
                if not self._session_image_captured:
                    continue
                initial_path = self._session_initial_image_path
                for f in icon_dir.iterdir():
                    # Only what this session wrote: the folder also holds every
                    # cover and screenshot an earlier session saved.
                    if (f.is_file() and str(f) != initial_path
                            and str(f) in self._session_new_files):
                        try:
                            f.unlink()
                        except Exception:
                            pass
            else:
                import shutil
                shutil.rmtree(icon_dir, ignore_errors=True)
        self._created_icon_dirs.clear()

    def accept(self):
        """Save completed — always close for real, never shelve."""
        self._force_close = True
        self._cancel_event.set()
        self._cancel_pictures()         # (those handed on at Save are not ours any more)
        self._exe_resolve_active = False
        self._web_search_active = False
        self._pending_search_payload = None
        super().accept()

    def reject(self):
        """Cancel — stop background work and discard the dialog."""
        self._force_close = True
        self._cancel_event.set()
        self._cancel_pictures()
        self._exe_resolve_active = False
        self._web_search_active = False
        self._pending_search_payload = None
        self._cancel_detection()
        self._cleanup_session_icon_dirs()
        if self._i18n_hooked:
            try:
                from i18n import get_engine as _get_i18n
                _get_i18n().language_changed.disconnect(self._on_language_changed)
            except (RuntimeError, TypeError):
                pass
            self._i18n_hooked = False
        super().reject()

    def cancel_background_work(self):
        """Stop what is running, and KEEP the dialog.

        reject() does the same stopping on its way out; this is the half
        that stands on its own, for the sidebar's "stop this" button. The
        dialog stays exactly as the user left it — nothing they typed is
        thrown away because a search was called off.
        """
        self._cancel_event.set()
        self._cancel_pictures()
        self._exe_resolve_active = False
        self._web_search_active = False
        self._pending_search_payload = None
        self._cancel_detection()
        # Cleared again shortly. The flag is what the running loops read
        # between calls, so it has to stand long enough to be seen — and
        # it can never STAY set, or the next search in this same dialog
        # would abort before it began.
        QTimer.singleShot(2000, self._cancel_event.clear)
        try:
            self._emit_bg_status("")
        except RuntimeError:
            pass

    def _cancel_detection(self):
        """Stop any running detection worker and signal scans to abort."""
        from core.save_detector import cancel_detection
        cancel_detection()
        if self._detect_worker and self._detect_worker.isRunning():
            try:
                self._detect_worker.found.disconnect(self._on_detected)
            except RuntimeError:
                pass
            self._detect_worker.stop()
            if not self._detect_worker.wait(5000):
                logger.warning("Detection worker did not stop within 5s — detaching")
            self._detect_worker.deleteLater()
            self._detect_worker = None

    def _emit_bg_status(self, status: str):
        """Update sidebar notice status (safe from worker threads via QueuedConnection)."""
        self._bg_notice_status = status or ""
        try:
            self.background_status_changed.emit(self._bg_notice_status)
        except RuntimeError:
            pass
        # Refresh action gates on the GUI thread (may be called from workers).
        QTimer.singleShot(0, self._sync_bg_action_gates)

    def _apply_window_chrome(self):
        """Theme-coloured native window fill before the first paint.

        Without this, Windows maps a white client area for one frame while
        Qt resolves stylesheets — the flash seen on every Add/Edit open.
        """
        bg = QColor(palette("bg"))
        fg = QColor(palette("text"))
        card = QColor(palette("bg_card"))
        pal = self.palette()
        pal.setColor(QPalette.ColorRole.Window, bg)
        pal.setColor(QPalette.ColorRole.Base, card)
        pal.setColor(QPalette.ColorRole.AlternateBase, bg)
        pal.setColor(QPalette.ColorRole.Button, bg)
        pal.setColor(QPalette.ColorRole.WindowText, fg)
        pal.setColor(QPalette.ColorRole.Text, fg)
        self.setPalette(pal)
        self.setAutoFillBackground(True)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(
            f"QDialog {{ background-color: {palette('bg')}; color: {palette('text')}; }}"
            f"QScrollArea {{ background: transparent; }}"
        )
        try:
            from ui.helpers import set_dark_title_bar
            set_dark_title_bar(self)
        except Exception:
            pass



    def show_settled(self):
        """Map the window at its already-chosen size with no white flash.

        Geometry is set by ``show_and_build`` before this runs — no
        ``adjustSize`` / re-center here (that caused the resize-then-move jump).
        """
        self._apply_window_chrome()
        self.setWindowOpacity(0.0)
        self.setUpdatesEnabled(False)
        try:
            QDialog.show(self)
            self.ensurePolished()
            if hasattr(self, "_engine_edit"):
                self._apply_engine_width()
                self._engine_fit_deferred = False
            if hasattr(self, "_tag_container"):
                try:
                    self._repin_tag_strip_width()
                except Exception:
                    pass
        finally:
            self.setUpdatesEnabled(True)
        self.repaint()
        QApplication.processEvents(
            QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
        self.setWindowOpacity(1.0)
        self.raise_()
        self.activateWindow()

    def shelve_nav_label(self) -> str:
        """Sidebar entry text: game hint + which background job is running."""
        editing = bool(self._editing_entry)
        mode = "edit" if editing else "add"
        name = ""
        if hasattr(self, "_name_edit"):
            name = self._name_edit.text().strip()
        if not name and self._editing_entry:
            name = (self._editing_entry.name or "").strip()
        if len(name) > 18:
            name = name[:16] + "…"
        busy = self._has_shelvable_work() or self._bg_notice_status == "running"
        if busy:
            kind = self._bg_work_kind or "search"
            op = t(f"add_game.shelved_op_{kind}")
            return f"{name} — {op}" if name else t(f"add_game.shelved_nav_{mode}_{kind}")
        if self._bg_notice_status == "failed":
            op = t("add_game.shelved_op_failed")
            return f"{name} — {op}" if name else t(f"add_game.shelved_nav_{mode}_failed")
        op = t("add_game.shelved_op_done")
        return f"{name} — {op}" if name else t(f"add_game.shelved_nav_{mode}_done")

    def shelve_nav_tooltip(self) -> str:
        """Sidebar tip matching the current background job."""
        editing = bool(self._editing_entry)
        mode = "edit" if editing else "add"
        busy = self._has_shelvable_work() or self._bg_notice_status == "running"
        if busy:
            kind = self._bg_work_kind or "search"
            return t(f"add_game.shelved_tooltip_{mode}_{kind}")
        if self._bg_notice_status == "failed":
            return t(f"add_game.shelved_tooltip_{mode}_failed")
        return t(f"add_game.shelved_tooltip_{mode}_done")

    def _has_shelvable_work(self) -> bool:
        """Exe resolve, web search, path detect or pictures still in flight — ✕ shelves."""
        return self._save_blocked() or self._extra_pending > 0

    def _save_blocked(self) -> bool:
        """Work that has to finish before Save: what it finds is not on the form yet.
        Pictures are not among it - they only add to the game, and Save does not wait."""
        return bool(self._exe_resolve_active or self._web_search_active
                    or self._detection_in_progress)

    def _shelve(self):
        """Hide while background work continues; sidebar brings this back.

        Callers must use ``show()`` (not ``exec()``). Critical order: hide
        *while still WindowModal* so Qt runs leaveModal; setting NonModal
        first would skip leaveModal and leave the main window input-blocked
        forever (common after drag-and-drop → URL resolve → ✕).
        """
        # RAM cleanup on shelve, not just on close: every Add/Edit open makes
        # a NEW dialog instance, so a hidden-but-alive shelved dialog that
        # keeps its decoded images stacks a full-screen pixmap (+ the shared
        # view cache entries) on top of each later open — exactly the growing
        # peaks that made reopening the panel cost more RAM every time. Close
        # the modal viewer and drop its source reference; the thumbnail strip
        # re-decodes on demand if the viewer is opened again.
        from ui.helpers import clear_view_cache as _clear_view_cache
        _clear_view_cache()
        _mdl = getattr(self, "_modal_viewer_dlg", None)
        if _mdl is not None:
            try:
                _mdl.accept()
            except RuntimeError:
                pass
            self._modal_viewer_dlg = None
        _src = getattr(self, "_modal_src", None)
        if _src is not None:
            _src["px"] = None
            _src["fitted"] = None
        self.hide()
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.shelved.emit()

    def unshelve(self):
        """Re-show after a sidebar click; replay any search result stored while hidden."""
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self.show()
        self.raise_()
        self.activateWindow()
        pending = self._pending_search_payload
        if pending is not None:
            self._pending_search_payload = None
            self._on_search_finished(*pending)

    def closeEvent(self, event):
        # Cancel any in-flight section/populate pump.
        self._build_gen = getattr(self, "_build_gen", 0) + 1
        self._stop_deferred_busy()
        # ✕ while a search runs = put away (like the batch web-search panel).
        # Accept / Cancel set _force_close so they always tear down for real.
        if (not self._force_close
                and self._has_shelvable_work()
                and not self._cancel_event.is_set()):
            event.ignore()
            self._shelve()
            return
        self._force_close = True
        self._cancel_event.set()
        self._cancel_pictures()
        self._exe_resolve_active = False
        self._web_search_active = False
        self._pending_search_payload = None
        self._cancel_detection()
        self._cleanup_session_icon_dirs()
        if self._i18n_hooked:
            try:
                from i18n import get_engine as _get_i18n
                _get_i18n().language_changed.disconnect(self._on_language_changed)
            except (RuntimeError, TypeError):
                pass
            self._i18n_hooked = False
        save_dialog_geometry(self)
        # RAM cleanup: the full-screen decoded images shown in the modal
        # viewer are held by the view cache (up to ~192 MB). The dialog is
        # closing — nobody will browse them again, so release them now.
        from ui.helpers import clear_view_cache as _clear_view_cache, trim_process_memory
        _clear_view_cache()
        super().closeEvent(event)
        QTimer.singleShot(250, trim_process_memory)

    # ── Save ──────────────────────────────────────────────────────────────────


    def _get_all_and_excluded_paths(self) -> tuple[list[str], list[str]]:
        """Return (all_paths, excluded_paths) from the current path-row list.

        Unchecking a row here — whether it was manually added or
        auto-detected — is a soft, reversible exclusion: the path stays in
        save_paths (still shown, still re-includable any time by checking
        it again) and is simply skipped when an actual backup runs. It is
        NOT removed from the list; only the trash icon in the save-scan
        confirmation dialog does that (and that removal is a separate,
        harder action recorded for restoration under that game's
        Settings/Preferences).
        """
        all_paths: list[str] = []
        excluded: list[str] = []
        for i in range(self._paths_layout.count()):
            item = self._paths_layout.itemAt(i)
            widget = item.widget() if item else None
            if isinstance(widget, PathRow):
                p = widget.get_path()
                all_paths.append(p)
                if not widget.is_checked():
                    excluded.append(p)
        return all_paths, excluded

    def _persist_removed_paths(self, game_id: str, final_paths: list[str]):
        """Record this session's trashed rows in the ignored-paths store.

        Same store the save-confirmation panel writes to, so the paths show
        up under "Ignored paths" for this game AND under "Excluded save
        paths" in Settings, and stop being proposed by future scans. Called
        on Save only — Cancel must leave the store untouched.

        *final_paths* is the list actually being written to the entry: a row
        deleted and then re-added during the same session is back in it, and
        must not be ignored (it would otherwise be filtered out of every
        future scan while still sitting in save_paths).
        """
        removed = [p for p in self._removed_paths if p not in final_paths]
        if not game_id or not removed:
            return
        try:
            from core.config_manager import get_config
            config = get_config()
            store = {k: list(v) for k, v in config.get("auto_scan_deleted_paths", {}).items()}
            existing = store.get(game_id, [])
            merged = existing + [p for p in removed if p not in existing]
            if merged != existing:
                store[game_id] = merged
                config.set("auto_scan_deleted_paths", store)
                logger.info(
                    f"Ignored {len(merged) - len(existing)} deleted save path(s) for game {game_id}")
        except Exception as e:
            logger.warning(f"Could not record deleted save paths for {game_id}: {e}")

    # ── Tag input: ghost completion + commit ─────────────────────────────────

    def _known_tags_pool(self) -> list[str]:
        """All tags registered across the library (cleaned, case-insensitively
        deduped, alphabetical) — the ghost-completion vocabulary. Built once
        per dialog: the library doesn't change while the dialog is open."""
        pool = getattr(self, '_known_tags_cache', None)
        if pool is None:
            from core.library import tag_merge_key
            seen: dict[str, str] = {}
            try:
                for g in get_library().all_games():
                    for x in (g.tags or []):
                        for ct in self._split_tag_text(x):
                            seen.setdefault(tag_merge_key(ct), ct)
            except Exception:
                logger.debug("Tag pool build failed", exc_info=True)
            pool = sorted(seen.values(), key=str.casefold)
            self._known_tags_cache = pool
        return pool

    def _current_tag_segment(self) -> str:
        """The text after the last comma (the tag being typed right now)."""
        return self._tag_input.text().rpartition(',')[2].lstrip()

    def _tag_suggestions(self) -> list[str]:
        """Registered tags matching the current segment (contains-match,
        case-insensitive; prefix matches first so ↓ starts on the best
        completion). Tags already on the entry are never offered."""
        seg = self._current_tag_segment()
        if not seg:
            return []
        from core.library import tag_merge_key
        seg_cf = seg.casefold()
        existing = {tag_merge_key(x) for x in getattr(self, '_tags', [])}
        matches = [c for c in self._known_tags_pool()
                   if seg_cf in c.casefold() and tag_merge_key(c) not in existing]
        matches.sort(key=lambda c: (not c.casefold().startswith(seg_cf), c.casefold()))
        return matches[:50]

    def _update_tag_suggest(self):
        """Refresh the popup while typing. EVERY text edit returns to the
        NULL selection (keep_selection=False): only explicit ↓/↑
        navigation may highlight a row, so after browsing with the arrows
        a keystroke always gives the ghost-free state back and Enter means
        "commit my text" again."""
        matches = self._tag_suggestions()
        self._tag_suggest_matches = matches
        if not matches:
            self._hide_tag_suggest()
            return
        if not self._tag_input.hasFocus():
            return          # never OPEN unfocused; FocusOut hides
        self._tag_suggest.set_items(matches, select_first=False,
                                    keep_selection=False)
        self._tag_input.set_ghost("")
        pos = self._tag_input.mapTo(self, QPoint(0, self._tag_input.height()))
        self._tag_suggest.move(pos)
        self._tag_suggest.setFixedWidth(max(self._tag_input.width(), 200))
        self._tag_suggest.show()
        self._tag_suggest.raise_()
        self._apply_tag_ghost()

    def _hide_tag_suggest(self):
        if self._tag_suggest.isVisible():
            self._tag_suggest.hide()
        self._tag_input.set_ghost("")

    def _apply_tag_ghost(self):
        """Mirror the HIGHLIGHTED popup tag into the input as a paint-only
        hint: typed 'av' + highlighted 'Avventura' paints 'ventura'; a
        non-prefix match is shown as '  —  name'. No highlight, no ghost."""
        picked = self._tag_suggest_current()
        seg = self._current_tag_segment()
        if not picked or not seg:
            self._tag_input.set_ghost("")
            return
        if picked.casefold().startswith(seg.casefold()) and len(picked) > len(seg):
            self._tag_input.set_ghost(picked[len(seg):])
        else:
            self._tag_input.set_ghost(f"  —  {picked}")

    def _tag_suggest_current(self) -> str:
        """The highlighted popup tag, or "" when the popup is closed or the
        user hasn't navigated to a row yet."""
        if not self._tag_suggest.isVisible():
            return ""
        row = self._tag_suggest.current_row()
        m = self._tag_suggest_matches
        return m[row] if 0 <= row < len(m) else ""

    def _on_tag_suggest_clicked(self, row: int):
        m = self._tag_suggest_matches
        if 0 <= row < len(m):
            self._complete_tag_text(m[row])

    def _complete_tag_text(self, match: str):
        """Confirming the highlighted suggestion (Enter on it, a row click,
        or a click on the painted ghost) COMPLETES THE TEXT: the current
        segment becomes the registered tag, as physical text — NO chip is
        added yet. The user then either types ", " and continues with the
        next tag, or presses Enter again (no highlight anymore) to commit
        everything as chips."""
        if not match:
            return
        head, sep, _seg = self._tag_input.text().rpartition(',')
        self._tag_input.setText((head + sep + ' ' if sep else '') + match)
        self._hide_tag_suggest()   # highlight consumed — next Enter commits

    def _add_tag_from_input(self):
        # Enter COMPLETES the highlighted suggestion when the user
        # navigated the popup (↓/↑) — see _complete_tag_text; with no
        # highlight it commits the text AS TYPED, so a brand-new tag that
        # happens to prefix a registered one is always enterable. A comma
        # separates several tags entered in one go — "action, rpg, indie"
        # becomes three chips (whitespace around each comma is irrelevant);
        # each piece is cleaned and de-duplicated.
        picked = self._tag_suggest_current()
        if picked:
            self._complete_tag_text(picked)
            return
        added = False
        from core.library import tag_merge_key
        _existing = {tag_merge_key(x) for x in self._tags}
        # A typed tag that matches a CATALOG tag joins the established
        # spelling ("adventure" → "Adventure", "2d-game" → "2D Game"):
        # case/separator variants must merge, never branch a duplicate in
        # the library.
        _canon = {tag_merge_key(p): p for p in self._known_tags_pool()}
        for tag in self._split_tag_text(self._tag_input.text()):
            tag = _canon.get(tag_merge_key(tag), tag)
            if tag_merge_key(tag) not in _existing:
                _existing.add(tag_merge_key(tag))
                self._tags.append(tag)
                added = True
        if added:
            self._rebuild_tag_chips()
        self._tag_input.clear()

    def eventFilter(self, obj, event):
        """↓/↑/Esc routing for the tag input's suggestion popup. ↓ opens
        the popup when hidden (first press lands on the first row); with it
        open, arrows move the highlight and the ghost follows — and ↑ from
        the FIRST row returns to the null selection (no highlight, no
        ghost), so the arrows can always walk back out of the list. Esc
        closes the popup WITHOUT closing the dialog. Focus loss hides
        it."""
        if obj is getattr(self, '_exe_edit', None) and event.type() == QEvent.Type.Resize:
            self._position_exe_version_btn()
            return False
        if obj is getattr(self, '_tag_input', None):
            if event.type() == QEvent.Type.KeyPress:
                key = event.key()
                if key in (Qt.Key.Key_Down, Qt.Key.Key_Up):
                    if not self._tag_suggest.isVisible() and key == Qt.Key.Key_Down:
                        self._update_tag_suggest()
                    if self._tag_suggest.isVisible():
                        if key == Qt.Key.Key_Up and self._tag_suggest.current_row() == 0:
                            self._tag_suggest.clear_selection()
                        else:
                            self._tag_suggest.move_selection(
                                1 if key == Qt.Key.Key_Down else -1)
                        self._apply_tag_ghost()
                        return True
                    return False
                if key == Qt.Key.Key_Escape and self._tag_suggest.isVisible():
                    self._hide_tag_suggest()
                    return True
            elif event.type() == QEvent.Type.FocusOut:
                self._hide_tag_suggest()
        return super().eventFilter(obj, event)

    def _remove_tag(self, tag: str):
        if tag in self._tags:
            self._tags.remove(tag)
            self._rebuild_tag_chips()

    def _rebuild_tag_chips(self):
        # Remove old chips
        while self._tag_chips_layout.count():
            item = self._tag_chips_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        # Insert chips — each chip is individually visible, layout left-aligned
        for i, tag in enumerate(self._tags):
            # '&' is QPushButton's mnemonic marker: escape it or a tag like
            # "rock & roll" renders as "rock _roll" (and HTML leftovers like
            # "&#039;" show up as "#039;").
            chip = QPushButton(f"{tag.replace('&', '&&')}  ✕")
            chip.setFixedHeight(scaled(22, self))
            chip.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            chip.setToolTip(tag)   # full text at a glance even while clipped
            chip.setCursor(Qt.CursorShape.PointingHandCursor)
            chip.setObjectName("add_tag_chip")
            chip.clicked.connect(lambda _, t=tag: self._remove_tag(t))
            self._tag_chips_layout.insertWidget(i, chip)

        # Pin the container's minimum width to the chips' REAL total extent:
        # widgetResizable sizes the container from its minimumSizeHint, and
        # any under-estimation (DPI/font-metric quirks) silently truncates
        # the scroll range — the arrows then can't reach the last chip's ✕
        # no matter what the scroll math does. An explicit minimum makes
        # the range exact by construction, so scrolling to sb.maximum()
        # ALWAYS ends with the last chip's closing ✕ (plus the trailing
        # margin) in view.
        chips = self._tag_chip_widgets()
        _m = self._tag_chips_layout.contentsMargins()
        _total = _m.left() + _m.right()
        for _w in chips:
            _total += self._tag_chip_width(_w)
        if len(chips) > 1:
            _total += self._tag_chips_layout.spacing() * (len(chips) - 1)
        self._tag_container.setMinimumWidth(_total)
        self._tag_scroll.horizontalScrollBar().setValue(0)

        # Deferred: the scroll range only settles after this rebuild's
        # layout pass (the rangeChanged hook covers later changes too).
        # _repin corrects the estimate with REAL geometry: sizeHint-based
        # totals drift a few px under DPI scaling, and a short range means
        # the last chip's rounded end stays clipped even at sb.maximum().
        # While hidden, show_settled runs _repin before the first paint.
        if self.isVisible():
            QTimer.singleShot(0, self._repin_tag_strip_width)

    def _repin_tag_strip_width(self):
        """Post-layout pass: pin the container to the LAYOUT's own minimum
        width. The rebuild-time estimate can come out a few px short
        (style/DPI rounding); a short container makes the layout compress
        chip spacing, so measuring chip positions would under-correct —
        the layout's minimumSize is the exact uncompressed extent, and
        with it scrolling to maximum() always shows the last chip WHOLE:
        ✕, rounded border, plus the 12 px trailing margin."""
        try:
            real = self._tag_chips_layout.minimumSize().width()
            if real > self._tag_container.minimumWidth():
                self._tag_container.setMinimumWidth(real)
            self._update_tag_arrow_states()
        except RuntimeError:
            pass

    def _tag_chip_widgets(self) -> list:
        out = []
        for i in range(self._tag_chips_layout.count()):
            w = self._tag_chips_layout.itemAt(i).widget()
            if w:
                out.append(w)
        return out

    @staticmethod
    def _tag_chip_width(w) -> int:
        """Effective chip width: sizeHint for the normal (Fixed-policy)
        chips, minimumWidth when a fixed width was forced on the widget."""
        return max(w.sizeHint().width(), w.minimumWidth())

    # Below this residue the strip edge counts as ON a chip boundary — it
    # swallows the 1-2px layout rounding that would otherwise offer a
    # useless micro-scroll step.
    _TAG_SNAP_PX = 8

    def _update_tag_arrow_states(self):
        """Arrows follow the real scroll range: visible only when the chips
        overflow the strip, and each side stays ENABLED exactly while that
        side still hides content — so a tag cut at the arrow's edge can
        always be scrolled the rest of the way into view."""
        try:
            sb = self._tag_scroll.horizontalScrollBar()
            overflow = sb.maximum() > self._TAG_SNAP_PX
            self._tag_left_btn.setVisible(overflow)
            self._tag_right_btn.setVisible(overflow)
            self._tag_left_btn.setEnabled(sb.value() > 0)
            self._tag_right_btn.setEnabled(sb.value() < sb.maximum())
        except RuntimeError:
            pass

    # ── URL bubble helpers ───────────────────────────────────────────────────
    def _add_url_from_input(self):
        url = self._url_input.text().strip()
        if url and url not in self._store_urls:
            # Auto-prefix http if missing
            if url and "://" not in url:
                url = "https://" + url
            self._store_urls.append(url)
            self._url_input.clear()
            self._rebuild_url_chips()

    def _remove_url(self, url: str):
        if url in self._store_urls:
            self._store_urls.remove(url)
        self._rebuild_url_chips()

    def _rebuild_url_chips(self):
        while self._url_chips_layout.count():
            item = self._url_chips_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        for i, url in enumerate(self._store_urls):
            # Label part (clickable to open, bounded to 10 characters max)
            raw_host = url.replace("https://", "").replace("http://", "").split("/")[0]
            label = raw_host[:10] if len(raw_host) > 10 else raw_host
            chip_frame = QFrame()
            chip_frame.setFixedHeight(scaled(22, self))
            chip_frame.setSizePolicy(
                QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            chip_frame.setObjectName("url_chip")
            chip_inner = QHBoxLayout(chip_frame)
            chip_inner.setContentsMargins(6, 0, 2, 0)
            chip_inner.setSpacing(2)

            lbl_btn = QPushButton(label)
            lbl_btn.setFlat(True)
            lbl_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            lbl_btn.setObjectName("url_chip_link")
            # (a web page only: the link came off a scraped page or an imported configuration - see open_web_page)
            lbl_btn.clicked.connect(lambda _, u=url: open_web_page(u))
            lbl_btn.setToolTip(url)

            rm_btn = QPushButton("✕")
            rm_btn.setFlat(True)
            rm_btn.setFixedSize(scaled(16, self), scaled(16, self))
            rm_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            rm_btn.setToolTip(t('add_game.remove_url_tooltip'))
            rm_btn.setObjectName("url_chip_remove")
            rm_btn.clicked.connect(lambda _, u=url: self._remove_url(u))

            chip_inner.addWidget(lbl_btn)
            chip_inner.addWidget(rm_btn)
            self._url_chips_layout.insertWidget(i, chip_frame)

        chips = self._url_chip_widgets()
        has = bool(chips)
        self._url_chip_group.setVisible(has)
        self._url_strip_frame.setVisible(has)
        if not has:
            self._url_left_btn.setVisible(False)
            self._url_right_btn.setVisible(False)
            self._url_container.setMinimumWidth(1)
            self._update_url_arrow_states()
            return

        _m = self._url_chips_layout.contentsMargins()
        widths = [max(w.sizeHint().width(), w.minimumWidth()) for w in chips]
        _total = _m.left() + _m.right() + sum(widths)
        if len(chips) > 1:
            _total += self._url_chips_layout.spacing() * (len(chips) - 1)
        self._url_container.setMinimumWidth(max(_total, 1))
        # ONE chip at a time — which is what makes the arrows arrows. A
        # viewport two or three chips wide showed most of a short list at
        # once and left the arrows with nothing to do until the fourth,
        # while a long list moved by most-of-a-screenful and skipped past
        # the chip you were reading. Sized to the WIDEST chip, so none of
        # them is ever shown half.
        # The frame is not the viewport: between them sit the strip's own
        # padding and the scroll area's frame. Leaving those out made the
        # viewport a few pixels narrower than one chip, so a SINGLE chip
        # overflowed and offered arrows with nowhere to go.
        _sm = self._url_strip_frame.layout().contentsMargins()
        _inset = (_m.left() + _m.right() + _sm.left() + _sm.right()
                  + self._url_scroll.frameWidth() * 2)
        view_w = (max(widths) if widths else 0) + _inset
        self._url_strip_frame.setFixedWidth(
            max(view_w, scaled(60, self, min_px=52)))
        self._url_scroll.horizontalScrollBar().setValue(0)
        if self.isVisible():
            QTimer.singleShot(0, self._repin_url_strip_width)
        self._update_url_arrow_states()

    def _url_chip_widgets(self) -> list:
        out = []
        for i in range(self._url_chips_layout.count()):
            w = self._url_chips_layout.itemAt(i).widget()
            if w:
                out.append(w)
        return out

    def _repin_url_strip_width(self):
        try:
            real = self._url_chips_layout.minimumSize().width()
            if real > self._url_container.minimumWidth():
                self._url_container.setMinimumWidth(real)
            self._update_url_arrow_states()
        except RuntimeError:
            pass

    def _update_url_arrow_states(self):
        try:
            sb = self._url_scroll.horizontalScrollBar()
            overflow = sb.maximum() > 0
            self._url_left_btn.setVisible(overflow)
            self._url_right_btn.setVisible(overflow)
            self._url_left_btn.setEnabled(sb.value() > 0)
            self._url_right_btn.setEnabled(sb.value() < sb.maximum())
        except RuntimeError:
            pass


    def _url_chip_stop(self, w) -> int:
        """Where the strip must sit for chip *w* to be the one on show."""
        return max(0, w.x() - self._url_chips_layout.contentsMargins().left())

    def _scroll_urls_left(self):
        # One chip back, not one viewport: the strip is a chip wide, and a
        # step measured in viewports is a step measured in chips only by
        # coincidence.
        sb = self._url_scroll.horizontalScrollBar()
        here = sb.value()
        target = 0
        for w in self._url_chip_widgets():
            stop = self._url_chip_stop(w)
            if stop < here - 1:
                target = stop
        if target <= self._TAG_SNAP_PX:
            target = 0
        sb.setValue(max(target, 0))
        self._update_url_arrow_states()

    def _scroll_urls_right(self):
        sb = self._url_scroll.horizontalScrollBar()
        here = sb.value()
        for w in self._url_chip_widgets():
            stop = self._url_chip_stop(w)
            if stop > here + 1:
                sb.setValue(min(stop, sb.maximum()))
                self._update_url_arrow_states()
                return
        sb.setValue(sb.maximum())
        self._update_url_arrow_states()

    def _scroll_tags_left(self):
        """Step the strip LEFT. Each click moves by a fixed fraction of the
        viewport; when the START of the nearest left-clipped chip is within
        reach of one step, the scroll SNAPS exactly onto it, and the final
        step snaps onto 0 — the walk always terminates at the first chip.
        Long chips take several clicks, mirroring _scroll_tags_right."""
        sb = self._tag_scroll.horizontalScrollBar()
        vw = self._tag_scroll.viewport().width()
        step = max(40, int(vw * 0.6))
        target = sb.value() - step
        left_edge = sb.value()
        for w in reversed(self._tag_chip_widgets()):
            if w.x() < left_edge:
                start_target = w.x() - 8
                if start_target >= target:
                    target = start_target   # snap onto the chip's start
                break
        if target <= self._TAG_SNAP_PX:
            target = 0
        sb.setValue(max(target, 0))
        self._update_tag_arrow_states()

    def _scroll_tags_right(self):
        """Step the strip RIGHT until the clipped chip's closing ✕ comes
        into view. Each click advances by a fixed fraction of the viewport;
        when the END of the chip cut at the arrow's edge (its ✕, the chip's
        delimiter) is within reach of one step, the scroll SNAPS exactly
        onto it — a long tag is walked through click by click and never
        left stranded half-hidden (the pinned container width guarantees
        sb.maximum() reaches the last chip's ✕)."""
        sb = self._tag_scroll.horizontalScrollBar()
        vw = self._tag_scroll.viewport().width()
        step = max(40, int(vw * 0.6))
        target = sb.value() + step
        right_edge = sb.value() + vw
        for w in self._tag_chip_widgets():
            if w.x() + w.width() > right_edge:
                end_target = w.x() + w.width() + 8 - vw
                if end_target <= target:
                    target = end_target     # snap onto the chip's ✕
                break
        if sb.maximum() - target <= self._TAG_SNAP_PX:
            target = sb.maximum()
        sb.setValue(min(target, sb.maximum()))
        self._update_tag_arrow_states()

    def _populate_category_combo(self):
        """Fill the category combo with the folder tree (indented)."""
        from core.config_manager import get_config
        from ui.widgets.library_folders import _flatten_folders, _ensure_children_field
        self._category_combo.clear()
        self._category_combo.addItem(t("library.no_folder"), "")
        folders = get_config().get("library_folders", [])
        _ensure_children_field(folders)
        for path, color_key, depth in _flatten_folders(folders):
            indent = "  " * depth
            name = path.split("/")[-1]
            px = QPixmap(12, 12)
            px.fill(QColor(palette(color_key)))
            self._category_combo.addItem(QIcon(px), f"{indent}{name}", path)

    def _ask_carry_saves(self, message_key: str, yes_key: str, no_key: str,
                         title_key: str = 'add_game.exe_carry_saves_title', **fmt) -> bool:
        """Yes/No about the save data of an executable change (default Yes)."""
        reply = question_window_modal(
            self, t(title_key), t(message_key, **fmt),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            default_button=QMessageBox.StandardButton.Yes,
            button_texts={
                QMessageBox.StandardButton.Yes: t(yes_key),
                QMessageBox.StandardButton.No: t(no_key),
            },
        )
        return reply == QMessageBox.StandardButton.Yes

    def _restore_backup_into_new_install(self, entry, old_exe: str, moved: dict) -> None:
        """The previous version's folder is GONE and the new one has no saves:
        there is nothing to copy, so offer the latest backup instead.

        Deliberately narrow, because a restore writes to every path the backup
        covers: only when the old install folder no longer exists (so the
        backup's install-relative paths resolve onto the NEW exe — with the old
        one still there they would resolve back onto it), only when every save
        path the game now has is empty (so nothing on disk can be overwritten),
        and never with a registry path in the list. Asked, never automatic.
        """
        from core.library import path_has_content
        from core.registry_saves import is_registry_path
        if not old_exe or Path(old_exe).parent.exists():
            return
        paths = [p for p in (entry.save_paths or []) if p not in (entry.excluded_save_paths or [])]
        if (not paths or any(is_registry_path(p) for p in (entry.save_paths or []))
                or any(path_has_content(Path(p)) for p in paths)):
            return
        if not any(n in paths and not path_has_content(Path(o)) for o, n in moved.items()):
            return
        try:
            from core.backup import get_backup_manager
            bm = get_backup_manager()
            bid = bm.newest_trusted_backup_id(entry.id)
            if not bid or not self._ask_carry_saves(
                    'add_game.exe_restore_backup_msg',
                    yes_key='add_game.exe_restore_backup_yes',
                    no_key='add_game.exe_restore_backup_no'):
                return
            result = bm.restore_backup(bid, lib_game_id=entry.id)
            if not result.success:
                logger.warning(f"Restore into the new install failed for {entry.name}: "
                               f"{result.errors}")
                warning_window_modal(self, t('add_game.exe_carry_saves_title'),
                                     t('add_game.exe_restore_failed'))
        except Exception as e:
            logger.warning(f"Could not restore a backup into the new install of {entry.name}: {e}")

    def _carry_saves_after_exe_change(self, entry, old_exe: str, new_exe: str,
                                      moved: dict, prev_versions: set) -> None:
        """Bring the save DATA along after an executable moved or was added.

        Rebasing (see _add_game) only repoints SaveSync's own tracking: the
        path changes, and a new install whose save folder does not exist yet
        simply starts empty. Only install-RELATIVE save paths are ever
        involved — an absolute one (AppData, Documents…) is the same for every
        version and has nothing to move.

        The primary moved (*moved*: old path → rebased path):

        - the new location holds nothing → the saves are copied across, no
          question asked (the same "restore" the in-game overlay's transfer
          does; the originals stay where they are);
        - it holds the very same files (compared by content hash) → nothing to
          do;
        - it holds DIFFERENT saves → only when SWITCHING between tracked
          versions (the old executable stays as a version): the current
          version's saves are MERGED into them if that was chosen (when the
          version was picked: _stage_switch_saves; asked here only if it was not) -
          every one of them ends up there, same-named files replaced after a copy
          is set aside, nothing removed. A folder that already holds all of them
          is left alone, and a folder that is unticked (not tracked) is never
          carried. A REPLACE has already been asked its own overwrite / keep-both
          question by _add_game before rebasing, and is never touched here;
        - the old location has nothing to copy from (the old version may be
          deleted) → offer the latest backup, see _restore_backup_into_new_install.

        A version added beside the primary (its install folder is new to the
        entry) gets the current saves copied in the same way when its folder
        holds nothing; if it already has some they are left alone, and the
        question is asked when that version is switched to.
        """
        from core.library import (copy_save_data, merge_save_data, path_has_content,
                                  rebase_path_for_new_exe, save_data_covered)
        # (a comparison still running for the pick is dropped: this asks for itself, and its answer
        # arriving in the middle of that question would ask a second one)
        self._switch_gen = getattr(self, "_switch_gen", 0) + 1
        self._switch_checking = set()
        versions = {p.casefold() for p in (entry.exe_path_versions or {})}
        switched = bool(old_exe) and old_exe.casefold() in versions
        untracked = set(entry.excluded_save_paths or [])

        # ── The primary moved ───────────────────────────────────────────
        differing = {}
        had_source = False
        for old_p, new_p in moved.items():
            if new_p in untracked:
                continue                # (unticked: not tracked, so not carried)
            old_path, new_path = Path(old_p), Path(new_p)
            if not path_has_content(old_path):
                continue
            had_source = True
            if not path_has_content(new_path):
                copy_save_data(old_path, new_path)
            elif switched and not save_data_covered(old_path, new_path):
                differing[old_p] = new_p
        if differing:
            choices = getattr(self, "_switch_choice", {})
            unanswered = [k for k in differing.items() if k not in choices]
            asked = None
            if unanswered:
                # (not picked from the version menu - the exe was changed some other way)
                asked = self._ask_carry_saves(
                    'add_game.exe_switch_conflict_msg',
                    yes_key='add_game.exe_switch_merge',
                    no_key='add_game.exe_switch_keep',
                    title_key='add_game.exe_switch_conflict_title')
            for pair in differing.items():
                merge = (choices[pair] == "merge") if pair in choices else bool(asked)
                if not merge:
                    continue
                old_p, new_p = pair
                ok, aside = merge_save_data(Path(old_p), Path(new_p))
                if aside is not None:
                    logger.info(f"Switch: files of {new_p} that were replaced are copied aside to {aside}")
                if not ok:
                    logger.warning(f"Switch: could not merge {old_p} into {new_p}")
        if moved and not had_source:
            # Nothing to copy from: the old version may have been deleted, and
            # its saves then only exist as backups.
            self._restore_backup_into_new_install(entry, old_exe, moved)

        # ── A version added beside the primary ──────────────────────────
        if not new_exe:
            return
        excluded = set(entry.excluded_save_paths or [])
        for ver_exe in (entry.exe_path_versions or {}):
            key = ver_exe.casefold()
            if key in prev_versions or (old_exe and key == old_exe.casefold()):
                continue
            for p in entry.save_paths or []:
                if p in excluded:
                    continue
                hit = rebase_path_for_new_exe(new_exe, ver_exe, p)
                if hit is None or hit[0] == p:
                    continue
                if path_has_content(Path(p)) and not path_has_content(Path(hit[0])):
                    copy_save_data(Path(p), Path(hit[0]))

    def _add_game(self):
        exe = self._exe_edit.text().strip()
        lib = get_library()

        from core.resolvers import is_launcher_url

        appid_from_field = self._appid_edit.text().strip()
        # A launcher URL belongs in appid (launch), never in exe_path. If one
        # landed in the exe field (legacy / paste), move it across.
        if exe and is_launcher_url(exe):
            if not appid_from_field:
                appid_from_field = exe
                self._appid_edit.setText(exe)
            self._exe_edit.clear()
            exe = ""

        _launcher_url = (
            appid_from_field if appid_from_field and is_launcher_url(appid_from_field)
            else ""
        )
        # Full launcher URL stays in appid so Play works before/without a
        # resolved filesystem exe. Fuzzy search fills exe_path later.
        appid = appid_from_field

        # Auto-fill game name from launcher URL when the parser has one
        name = self._name_edit.text().strip()
        if not name and _launcher_url:
            from core.resolvers import parse_launcher_url
            parsed = parse_launcher_url(_launcher_url)
            if parsed and parsed.get("game_name"):
                name = parsed["game_name"]
                self._name_edit.setText(name)

        # Now validate name
        if not name:
            self._status_lbl.setText(t('add_game.field_required', field=t('add_game.name')))
            self._status_lbl.setStyleSheet(f"color:{palette('error')};")
            return

        # Duplicate check (only for new games, not edits). Two identities,
        # because a launcher game may have neither field in common with the
        # stored entry: the resolved exe, and the launcher URL/appid — the
        # latter matters when resolution failed or picked a different exe
        # than the one recorded when the game was first added.
        if not self._editing_entry:
            existing = lib.get_by_exe(exe) if exe else None
            if existing is None:
                existing = self._find_game_by_launcher(_launcher_url, appid or "")
            if existing:
                self._editing_entry = existing

        # A new game whose program sits in a Steam library: Play can start it through Steam, so the launch URL is recorded now.
        if not self._editing_entry and exe and not appid:
            from core.resolvers import launcher_url_for_exe
            appid = launcher_url_for_exe(exe) or ""
            if appid:
                self._appid_edit.setText(appid)

        # For brand-new games without launcher URLs or save paths, require valid executable if entered
        if not self._editing_entry and exe and not Path(exe).exists() and not _launcher_url:
            self._status_lbl.setText(t('add_game.executable_not_found', exe=exe))
            fs = scaled(12, self)
            self._status_lbl.setStyleSheet(f"color:{palette('warning')};font-size:{fs}px;")
            return
        if not exe and not _launcher_url and not self._editing_entry:
            # Manual-path games may have no exe; allow only when editing or
            # when save paths already exist on the form — otherwise require
            # something to launch/track. Existing flow already allows empty
            # exe for library games added by save folder; keep that.
            pass


        if self._archived is not None and self._editing_entry:
            self._save_archived_card(name, exe, appid)
            return

        if self._editing_entry:
            entry = self._editing_entry
            old_exe = entry.exe_path or ""
            # Capture the path list BEFORE we overwrite it, so rows the user
            # hard-deleted (via _remove_path) can be detected and their
            # provisional backups pruned on save (see the resolve call below).
            _prev_save_paths = set(entry.save_paths or [])
            # …and what else a backup is made of, to tell at the end whether
            # the edit changed it (see config_changed).
            _prev_excluded = set(entry.excluded_save_paths or [])
            _prev_file_excl = self._file_exclusions_snapshot(entry.id)
            _prev_name = entry.name or ""
            _prev_details = self._details_snapshot(entry)
            _prev_versions = {p.casefold() for p in (entry.exe_path_versions or {})}
            entry.name       = name
            entry.exe_path   = exe
            if exe and exe != old_exe:
                entry.record_exe_hints(exe)
            entry.exe_path_versions = {
                p: lbl for p, lbl in self._exe_versions.items()
                if not exe or p.casefold() != exe.casefold()
            }

            # Auto-rebase install-relative paths if executable path changed or relative paths used
            raw_all_paths, raw_excluded_paths = self._get_all_and_excluded_paths()
            # If the exe moved AND the new location already has its own save
            # content (a second, independent save history — not an empty
            # reinstall target), rebasing onto it would silently start
            # treating the two as the same. Ask once, for all paths together;
            # declining (or closing the box) leaves every path exactly where
            # it was, same "keep both" default the in-game overlay uses.
            _skip_rebase = False
            # Switching between tracked versions (the old exe stays as one) is
            # not asked here: whether the two versions' saves are the same is
            # decided afterwards by content hash — see _carry_saves_after_exe_change.
            _switching = bool(old_exe) and old_exe.casefold() in {
                p.casefold() for p in self._exe_versions}
            if old_exe and exe and old_exe != exe and not _switching:
                from core.library import (rebase_targets_have_existing_saves,
                                          rebase_targets_identical)
                if (rebase_targets_have_existing_saves(old_exe, exe, raw_all_paths)
                        and not rebase_targets_identical(old_exe, exe, raw_all_paths)):
                    reply = question_window_modal(
                        self, t('add_game.exe_overwrite_conflict_title'),
                        t('add_game.exe_overwrite_conflict_msg'),
                        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                        default_button=QMessageBox.StandardButton.No,
                        button_texts={
                            QMessageBox.StandardButton.Yes: t('add_game.exe_overwrite'),
                            QMessageBox.StandardButton.No: t('sync.keep_both'),
                        },
                    )
                    _skip_rebase = reply != QMessageBox.StandardButton.Yes
            all_paths = []
            excluded_paths = []
            # old path -> the path it was rebased onto, for the save data that
            # has to follow (see _carry_saves_after_exe_change).
            _moved_paths: dict[str, str] = {}
            from core.registry_saves import is_registry_path
            for p in raw_all_paths:
                rebased_p = p
                is_excl = p in raw_excluded_paths
                if is_registry_path(p):
                    # A registry key is not a file path. To pathlib
                    # "registry:HKCU\..." has no drive, so it read as RELATIVE
                    # and was joined onto the install folder - every Save of a
                    # game with a registry save turned it into a folder that
                    # does not exist, and its backups lost the key.
                    all_paths.append(p)
                    if is_excl:
                        excluded_paths.append(p)
                    continue
                if not Path(p).is_absolute() and exe:
                    # User entered a relative path (e.g. saves/ or save/)
                    rebased_p = str(Path(exe).parent / p)
                    entry.record_path_chain(rebased_p, Path(p).as_posix())
                elif old_exe and exe and old_exe != exe and not _skip_rebase:
                    # Executable path updated to new location/version
                    from core.library import rebase_path_for_new_exe
                    hit = rebase_path_for_new_exe(old_exe, exe, p)
                    if hit is not None:
                        rebased_p, chain = hit
                        entry.record_path_chain(rebased_p, chain)
                        if rebased_p != p:
                            _moved_paths[p] = rebased_p
                all_paths.append(rebased_p)
                if is_excl:
                    excluded_paths.append(rebased_p)

            # A rebase already made on screen (switching version) is still a
            # move for the save data: the files are where the OLD path was.
            for _orig, _cur in self._ui_moved.items():
                if _cur in all_paths and _orig in _prev_save_paths:
                    _moved_paths.setdefault(_orig, _cur)
                    if self._ui_chains.get(_cur):
                        entry.record_path_chain(_cur, self._ui_chains[_cur])
            entry.save_paths = all_paths
            entry.excluded_save_paths = excluded_paths
            entry.save_paths_confirmed = len(all_paths) > 0
            checked_paths = [p for p in all_paths if p not in excluded_paths]
            
            # Update detection method if auto-detected paths were used
            if hasattr(self, '_detection_method') and checked_paths:
                entry.detection_method = self._detection_method
                # ALL auto-detection methods require confirmation at exit
                if self._detection_method in ['live_tracking', 'general_scan', 'filesystem']:
                    entry.requires_confirmation = True
                    entry.save_paths_confirmed = False  # Reset to require confirmation
            
            # Save description, category and tags
            entry.description = self._desc_edit.toPlainText().strip()
            entry.category = self._category_combo.currentData() or ""
            entry.tags = list(self._tags)
            entry.languages = list(self._languages)
            entry.version_overrides = self._staged_version_overrides(entry.exe_path or "")
            entry.developer  = self._developer_edit.text().strip()
            entry.release_year = self._year_edit.text().strip()
            entry.store_url  = ', '.join(self._store_urls)
            entry.engine     = self._engine_value()
            entry.reviews    = [dict(r) for r in self._reviews]
            # Persist which API source the metadata came from so replacement-tier
            # logic is correct the next time this dialog is opened.
            _fp = getattr(self, '_enrichment_source_fingerprint', {}) or {}
            if _fp.get('source'):
                entry.info_source = _fp['source']
            # Save launcher appid (from URL resolution or manual field)
            if not appid:
                appid = self._appid_edit.text().strip()
            if appid:
                entry.appid = appid
            # Save backup settings
            entry.auto_backup_enabled = self._auto_backup_cb.isChecked()
            entry.backup_interval_sec = self._backup_interval_spin.value() * 60

            # record_name() updates computed_folder_name AND name_history so
            # the sync/backup folder tracks the current title while history
            # preserves every past name for migration.
            old_folder_name = get_install_folder_name(
                entry.exe_path or "", entry.name, entry.id, entry.computed_folder_name
            )
            entry.record_name(name)
            # Disambiguate against any other game already occupying this folder
            # so two entries that share a title can't cross-contaminate their
            # saves/backups. Done BEFORE the icon-cache migration below so the
            # icon and the saves both land in the same (possibly suffixed) folder.
            entry.computed_folder_name = get_library().unique_folder_name(
                entry.computed_folder_name, entry.id
            )
            new_folder_name = entry.computed_folder_name or get_install_folder_name(
                entry.exe_path or "", entry.name, entry.id, entry.computed_folder_name
            )

            # Migrate icon cache folder if the name changed. This must never
            # lose the current icon — see migrate_icon_cache for the cases
            # (the old both-exist branch deleted the old folder wholesale,
            # icon included, when enrichment renamed without a new image).
            _cover_follows = self._image_path == self._cover_seen
            self._image_path = migrate_icon_cache(
                old_folder_name, new_folder_name, self._image_path,
            )
            if _cover_follows:
                self._cover_seen = self._image_path     # (moved with the folder)

            # Compress external images into cache; cached images are already compressed.
            _prev_icon = entry.icon_path
            entry.icon_path = self._ensure_cached_icon(
                self._image_path, entry.exe_path, entry.name, entry.id, entry.computed_folder_name,
            )
            if not entry.icon_path and _prev_icon:
                # Last-resort: keep a previously stored icon that still
                # exists (possibly under the renamed cache folder) instead
                # of silently dropping it.
                _cand = _prev_icon
                if not Path(_cand).exists() and old_folder_name and new_folder_name:
                    _cand = _cand.replace(
                        str(_ICON_CACHE_DIR / old_folder_name),
                        str(_ICON_CACHE_DIR / new_folder_name),
                    )
                if Path(_cand).exists():
                    entry.icon_path = _cand

            lib.update_game(entry)

            # Rebasing only repoints SaveSync's own tracking. Without this the
            # new install starts with no saves of its own and the path merely
            # changes: the data has to be carried across too.
            self._carry_saves_after_exe_change(
                entry, old_exe, exe, _moved_paths, _prev_versions)

            # A rename writes no backup, so nothing else would carry it into
            # the backup index (folder, title) or tell the provider it is
            # behind. Done here; the next sync moves the remote folder.
            if (_prev_name and _prev_name != entry.name) or old_folder_name != new_folder_name:
                try:
                    from core.backup import get_backup_manager
                    if get_backup_manager().apply_game_rename(
                            entry.id, entry.name, new_folder_name):
                        if entry.sync_status == "synced":
                            lib.update_game_fields(entry.id, sync_status="pending")
                except Exception as e:
                    logger.warning(
                        f"Could not carry the rename of {entry.name} into its "
                        f"backup index: {e}")

            # The cards picked to be merged into this one join it now that the edit itself is stored:
            # from here on the card is the merged one.
            entry = self._apply_staged_merges(entry)

            # Saving the edit dialog is a genuine confirmation (every path is
            # visible/checkable here), so temporary (pre-confirmation) session
            # backups are resolved PER PATH — a backup covering a row the user
            # deleted here is discarded, the rest are promoted to definitive.
            # Blanket-promoting would keep (and cloud-expose) a session backup
            # for a path that no longer exists, and blanket-discarding would
            # throw away backups for paths the user kept.
            _removed_paths = list(_prev_save_paths - set(all_paths))
            try:
                from core.backup import get_backup_manager
                _bm = get_backup_manager()
                if entry.save_paths_confirmed and not entry.requires_confirmation:
                    # Confirmed: discard removed rows' session backups, promote
                    # the rest (same net effect the auto-scan dialog produces).
                    _bm.resolve_pre_confirmation_backups(
                        entry.id, discarded_paths=_removed_paths,
                        note=t('main.auto_in_game'))
                elif _removed_paths:
                    # Not a full confirmation, but rows were deleted — drop only
                    # those paths' provisional backups; the rest stay provisional
                    # until the user confirms them (at exit or via the panel).
                    _bm.resolve_pre_confirmation_backups(
                        entry.id, discarded_paths=_removed_paths, promote_rest=False)
            except Exception as e:
                logger.warning(
                    f"Could not resolve pre-confirmation backups for {entry.name}: {e}")

            # Rows trashed here are ignored from now on — same treatment the
            # save-confirmation panel gives its trash icon.
            self._persist_removed_paths(entry.id, all_paths)

            self.game_added.emit(entry)

            # Save per-file exclusions from file browsers
            self._save_file_exclusions(entry.id)

            # Only now, with every part of the new configuration on disk: a
            # backup taken any earlier would have zipped the files the user
            # has just unticked.
            _changed = []
            if set(entry.save_paths or []) != _prev_save_paths:
                _changed.append("save paths")
            if set(entry.excluded_save_paths or []) != _prev_excluded:
                _changed.append("unticked folders")
            if self._file_exclusions_snapshot(entry.id) != _prev_file_excl:
                _changed.append("unticked files")
            if (entry.exe_path or "") != old_exe:
                _changed.append("install")
            if _changed:
                self.config_changed.emit(entry.id, ", ".join(_changed))
            # What the provider or another PC should hear of that a backup does not carry. A
            # rename is sent now unless a backup is already on its way (it carries the new
            # title, and "sync after backup" sends it); the rest only travels with the
            # configuration. Neither was told to anyone before: a rename was left "pending"
            # until something else happened to sync the game, and the rest changed nothing.
            _heard = []
            if ((_prev_name and _prev_name != entry.name or old_folder_name != new_folder_name)
                    and not _changed):
                _heard.append("name")
            if self._details_snapshot(entry) != _prev_details:
                _heard.append("details")
            if self._merge_cloud:
                _heard.append("merged")
                self._merge_cloud = False
            if _heard:
                self.details_changed.emit(entry.id, ", ".join(_heard))

        else:
            raw_all_paths, raw_excluded_paths = self._get_all_and_excluded_paths()
            all_paths = []
            excluded_paths = []
            from core.registry_saves import is_registry_path
            for p in raw_all_paths:
                rebased_p = p
                is_excl = p in raw_excluded_paths
                # (A registry key is not a relative folder: see the edit branch above.)
                if not is_registry_path(p) and not Path(p).is_absolute() and exe:
                    rebased_p = str(Path(exe).parent / p)
                all_paths.append(rebased_p)
                if is_excl:
                    excluded_paths.append(rebased_p)

            checked_paths = [p for p in all_paths if p not in excluded_paths]
            
            # Determine detection method
            detection_method = getattr(self, '_detection_method', 'manual')
            
            entry = GameEntry(
                name=name,
                exe_path=exe,
                save_paths=all_paths,
                excluded_save_paths=excluded_paths,
                auto_added=False,
                save_paths_confirmed=len(all_paths) > 0,
                detection_method=detection_method,
                requires_confirmation=(
                    not checked_paths
                    or detection_method in ['live_tracking', 'general_scan', 'filesystem']
                ),
                machine_id=get_machine_id(),
                auto_backup_enabled=self._auto_backup_cb.isChecked(),
                backup_interval_sec=self._backup_interval_spin.value() * 60,
                description=self._desc_edit.toPlainText().strip(),
                category=self._category_combo.currentData() or "",
                tags=list(self._tags),
                languages=list(self._languages),
                version_overrides=self._staged_version_overrides(exe or ""),
                appid=appid,
                developer=self._developer_edit.text().strip(),
                release_year=self._year_edit.text().strip(),
                store_url=', '.join(self._store_urls),
                info_source=(getattr(self, '_enrichment_source_fingerprint', {}) or {}).get('source', ''),
                computed_folder_name=get_folder_name_for_save(name, exe or "", ""),
                engine=self._engine_value(),
                reviews=[dict(r) for r in self._reviews],
            )
            # Initialise name_history for new entries so rename tracking works
            # from day one (record_name also sets computed_folder_name)
            entry.record_name(name)
            # …and the names as they are on disk. The title above has been
            # tidied for the library; the release folder still carries the
            # code and version, which is what a folder of saves kept under
            # the same release name will match on.
            entry.record_exe_hints(exe)
            entry.exe_path_versions = {
                p: lbl for p, lbl in self._exe_versions.items()
                if not exe or p.casefold() != exe.casefold()
            }
            # Isolate this game's folder from any other library entry sharing the
            # same title (add_game re-checks too, but the icon cache below keys off
            # computed_folder_name, so resolve it here first).
            entry.computed_folder_name = get_library().unique_folder_name(
                entry.computed_folder_name, entry.id
            )
            # The pictures that came in under whatever was typed meanwhile belong
            # in this folder, numbered apart from a game of the same title if need
            # be; the cover's path is read from where they are now.
            self._follow_icon_folder(_ICON_CACHE_DIR / get_install_folder_name(
                entry.exe_path or "", entry.name, entry.id, entry.computed_folder_name))
            # Compress external images into cache; cached images are already compressed.
            entry.icon_path = self._ensure_cached_icon(
                self._image_path, entry.exe_path, entry.name, entry.id, entry.computed_folder_name,
            )
            lib.add_game(entry)
            # Deferred until here on purpose: the ignored-paths store is keyed
            # by game id, which only exists once the entry has been built.
            self._persist_removed_paths(entry.id, all_paths)
            self.game_added.emit(entry)

            # Save per-file exclusions from file browsers
            self._save_file_exclusions(entry.id)

        # Versions split off with 🔀 become library cards of their own now that
        # the game they were tracked under is saved.
        self._create_split_entries(entry)

        # At save time, remove icon dirs created under OLD game names during this
        # session (a web-search rename creates a new folder; the original must
        # not linger). Keep only the final game's folder. Runs even when the
        # game was saved WITHOUT an icon — previously gated on having one, so a
        # renamed-but-imageless game left its original folder orphaned.
        if entry.icon_path:
            _keep_dir = Path(entry.icon_path).parent
        else:
            _keep_folder = get_install_folder_name(
                entry.exe_path or "", entry.name, entry.id, entry.computed_folder_name)
            _keep_dir = _ICON_CACHE_DIR / _keep_folder
        # The game's own cache folder stays whichever picture is the cover: a
        # cover from the install folder must not take the screenshots with it.
        self._prune_stale_icon_dirs(_keep_dir, _ICON_CACHE_DIR / get_install_folder_name(
            entry.exe_path or "", entry.name, entry.id, entry.computed_folder_name))

        # URL→exe fuzzy search in background (dialog may close immediately).
        # appid already holds the launch URL; only fill exe_path when found.
        if _launcher_url:
            cur_exe = (entry.exe_path or "").strip()
            needs_exe = (not cur_exe) or is_launcher_url(cur_exe)
            if needs_exe:
                host = self.window()
                if host is not None and hasattr(host, "schedule_launcher_exe_resolve"):
                    host.schedule_launcher_exe_resolve(
                        entry.id, _launcher_url,
                        game_name=entry.name or name or "",
                        shortcut_dir=getattr(self, "_shortcut_dir", None) or "",
                    )

        self._approve_own_launch_targets(entry)
        self._detach_pictures(entry)
        self.accept()

    def _save_archived_card(self, name: str, exe: str, appid: str) -> None:
        """Save for a game that is not installed (the Library's Not installed view): what the form says becomes
        that game's card beside its saves (core.archive_games) - that game's file, and nothing else. Not the
        library, which does not hold the game, and none of an edit's follow-ups that only a library game has:
        no saves carried to a new install, no backup folder renamed, no cards merged. Adding it to the library
        is the card's own button."""
        import copy as _copy
        from core import archive_games
        entry = _copy.deepcopy(self._editing_entry)
        if name and name != entry.name:
            for n in (entry.name, name):
                if n and n not in entry.name_history:
                    entry.name_history.append(n)
            entry.name = name               # (its backup folder stays: the saves are filed there)
        entry.exe_path = exe
        entry.exe_path_versions = {p: lbl for p, lbl in self._exe_versions.items()
                                   if not exe or p.casefold() != exe.casefold()}
        all_paths, excluded = self._get_all_and_excluded_paths()
        entry.save_paths = list(all_paths)
        entry.excluded_save_paths = [p for p in all_paths if p in excluded]
        entry.description = self._desc_edit.toPlainText().strip()
        entry.category = self._category_combo.currentData() or ""
        entry.tags = list(self._tags)
        entry.languages = list(self._languages)
        entry.version_overrides = self._staged_version_overrides(exe or "")
        entry.developer = self._developer_edit.text().strip()
        entry.release_year = self._year_edit.text().strip()
        entry.store_url = ', '.join(self._store_urls)
        entry.engine = self._engine_value()
        entry.reviews = [dict(r) for r in self._reviews]
        _fp = getattr(self, '_enrichment_source_fingerprint', {}) or {}
        if _fp.get('source'):
            entry.info_source = _fp['source']
        if appid:
            entry.appid = appid
        entry.auto_backup_enabled = self._auto_backup_cb.isChecked()
        entry.backup_interval_sec = self._backup_interval_spin.value() * 60
        icon = self._ensure_cached_icon(self._image_path, entry.exe_path, entry.name, entry.id,
                                        entry.computed_folder_name)
        if icon:
            entry.icon_path = icon
        archive_games.save_archived(self._archived, entry)
        # The picture kept is the one on the card; the folders a web search made under other names go.
        _own = _ICON_CACHE_DIR / get_install_folder_name(
            entry.exe_path or "", entry.name, entry.id, entry.computed_folder_name)
        self._prune_stale_icon_dirs(Path(entry.icon_path).parent if entry.icon_path else _own, _own)
        logger.info(f"Card of the not installed game {entry.name!r} saved beside its saves")
        self.archived_saved.emit(entry.id)
        self.accept()

    def _approve_own_launch_targets(self, entry) -> None:
        """The launch targets the player set or changed in this dialog are
        theirs: Play will not ask about them (core.launch_trust). One the card
        already had when it was opened is left as it was - answered on Play."""
        try:
            from core.launch_trust import approve
            at_open = getattr(self, "_launch_targets_at_open", set())
            for target in (entry.exe_path, entry.appid):
                if target and target.strip().casefold() not in at_open:
                    approve(entry.id, target)
        except Exception:
            logger.debug("Could not record the launch targets set in Add/Edit", exc_info=True)