"""
SaveSync - Save-path row widget for the Add/Edit Game dialog.

Extracted verbatim from ui/dialogs/add_game_dialog.py: the per-path row
(checkbox, size label, open/remove buttons, collapsible file browser) plus
its size-computation helpers. Registry-aware: virtual registry entries show
value counts and open in regedit. Pure move — no behavior change.
"""
import logging
import threading
from pathlib import Path
from typing import Optional

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QFrame, QVBoxLayout, QHBoxLayout, QLabel, QCheckBox, QToolButton,
    QSizePolicy,
)

from i18n import t
from core import fmt_size as _fmt_size
from ui.helpers import lock_min_size, open_in_file_manager, scaled
from ui.modal_helpers import information_window_modal

logger = logging.getLogger(__name__)


def _fmt_size_and_count(path_str: str, exclude_subdirs: Optional[set] = None, game_id: str = "",
                        excluded_files=None) -> str:
    """Size and count of what a backup of the folder would hold - core.backup.save_folder_totals: no
    engine data (Ren'Py's own ``sync`` mirror), asset folder or unticked file (*excluded_files*, and
    the game's recorded ones), and nothing under *exclude_subdirs*, the child paths tracked on rows
    of their own (a parent ``game/`` and a child ``game/saves/`` do not count the same files twice).

    Callers should run this in a background thread for large directories.
    """
    from core.registry_saves import is_registry_path, registry_value_count
    if is_registry_path(path_str):
        return f"({registry_value_count(path_str)} {t('file_list.registry_values')})"
    p = Path(path_str)
    if not (p.is_dir() or p.is_file()):
        return f"({t('common.empty')})"
    try:
        from core.backup import save_folder_totals
        c, s, _cut = save_folder_totals(path_str, game_id=game_id, excluded=excluded_files,
                                        skip_under=exclude_subdirs or ())
    except Exception:
        c, s = 0, 0
    if c == 0:
        return f"({t('common.empty')})"
    file_word = t('file_list.files') if c != 1 else t('file_list.file')
    return f"{_fmt_size(s)}  •  {c} {file_word}"


class PathRow(QFrame):
    """One save-path row with size, open, preview, remove, checkbox, and file browser."""
    remove_requested = Signal(str)

    def __init__(self, path_str: str, game_id: str = "", parent=None):
        super().__init__(parent)
        self._path = path_str
        self._game_id = game_id
        self._excluded_subdirs: set = set()  # child paths to exclude from size
        self.file_list = None  # FileListWidget (lazy)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setObjectName("path_row")
        self._build()

    def set_note(self, text: str, kind: str = "muted") -> None:
        """A line under the row saying what Save will do with this folder ("" for none).
        *kind* "accent": something will be done to it; "muted": nothing will."""
        from ui.styles.theme import palette
        lbl = self._note_lbl
        lbl.setText(text)
        lbl.setToolTip(text)
        lbl.setVisible(bool(text))
        color = palette("accent") if kind == "accent" else palette("text_secondary")
        lbl.setStyleSheet(f"color:{color};font-size:{scaled(11, self)}px;")

    def set_excluded_subdirs(self, excluded: set):
        """Set child paths whose files should be excluded from size calculation."""
        self._excluded_subdirs = excluded
        self._refresh_size()

    def _refresh_size(self):
        """Recompute size label in background thread - again on every tick or untick in the file list."""
        _path = self._path
        _excl = set(self._excluded_subdirs)
        _game_id = self._game_id
        _unticked = set()
        if self.file_list is not None:
            try:
                _unticked = self.file_list.get_excluded_files()
            except RuntimeError:
                pass
        info_lbl = self._info_lbl

        def _compute():
            text = _fmt_size_and_count(_path, _excl if _excl else None, _game_id, _unticked)
            try:
                from PySide6.QtCore import QMetaObject, Qt as QtConst, Q_ARG
                QMetaObject.invokeMethod(
                    info_lbl, "setText",
                    QtConst.ConnectionType.QueuedConnection,
                    Q_ARG(str, text),
                )
            except (RuntimeError, OSError):
                pass
        threading.Thread(target=_compute, daemon=True).start()

    def _version_label_for_path(self) -> str:
        """Which tracked exe VERSION's own install folder *self._path*
        physically sits under, or "" when it doesn't sit under any of
        them (an AppData/Documents-style path, genuinely shared across
        every version the same way — nothing here to disambiguate) or
        the game only has one tracked exe to begin with (nothing to
        disambiguate FROM). An absolute path only ever means one thing on
        its own; once a game has more than one install folder, though,
        which one a given save lives under stops being obvious from the
        path text alone."""
        if not self._game_id:
            return ""
        try:
            from core.library import get_library
            entry = get_library().get_by_id(self._game_id)
            if not entry:
                return ""
            exe_paths = entry.all_exe_paths()
            if len(exe_paths) <= 1:
                return ""
            p_resolved = Path(self._path).resolve()
        except (OSError, ValueError):
            return ""
        for exe_path, label in exe_paths:
            try:
                exe_dir = Path(exe_path).resolve().parent
                p_resolved.relative_to(exe_dir)
                # The actual version token, not the stored label — that
                # label frequently IS just the exe's own immediate parent
                # folder name (derive_exe_version_label only ever checked
                # one level up), which for a release nested one folder
                # deeper than its own versioned name carries no version at
                # all. find_version_near does the same nested-release walk
                # derive_display_name itself uses and returns the version
                # alone — confirmed against a real nested-release install
                # where the stored label was just the inner folder's bare
                # name, with the actual version one folder further up.
                # (a version typed by hand in Add/Edit for that exe comes first, as on the card)
                from core.library import manual_version
                from core.save_detector import find_version_near
                return (manual_version(getattr(entry, "version_overrides", None), exe_path)
                        or find_version_near(exe_path) or label)
            except (OSError, ValueError):
                continue
        return ""

    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 8, 10, 8)
        outer.setSpacing(4)

        row = QHBoxLayout()
        row.setSpacing(8)

        # Checkbox for path selection
        self.checkbox = QCheckBox()
        self.checkbox.setChecked(True)  # Default to checked
        self.checkbox.setToolTip(t('add_game.include_path'))
        self.checkbox.setObjectName("path_row_cb")

        # Truncated path label (registry entries show 🗝 + key, no scheme)
        from core.registry_saves import is_registry_path as _is_reg
        from core.registry_saves import registry_display as _reg_disp
        _disp = (f"🗝 {_reg_disp(self._path)}" if _is_reg(self._path)
                 else self._path)
        path_lbl = QLabel(_disp)
        path_lbl.setObjectName("path_row_path")
        path_lbl.setToolTip(_disp if not _is_reg(self._path)
                            else t('auto_scan.registry_key_tooltip'))
        path_lbl.setMinimumWidth(scaled(60, self))
        path_lbl.setWordWrap(False)

        # Version badge — only for a path that lives INSIDE a specific
        # tracked version's own install folder (see _version_label_for_path),
        # never shown at all for a single-version game or a path that's
        # genuinely shared across every version the same way.
        version_lbl = None
        _ver = self._version_label_for_path()
        if _ver:
            version_lbl = QLabel(_ver)
            version_lbl.setObjectName("path_row_version")
            version_lbl.setToolTip(t('add_game.path_version_tooltip', version=_ver))

        # Size info — computed asynchronously to avoid blocking the GUI
        # thread with rglob on large save directories.
        info_lbl = QLabel("...")
        info_lbl.setObjectName("path_row_info")
        self._info_lbl = info_lbl
        # Trigger initial size computation (no exclusions yet; updated by set_excluded_subdirs)
        self._refresh_size()

        # Buttons — locked chrome so narrow dialogs scroll H instead of clipping
        _btn = scaled(24, self, min_px=22)
        open_btn = QToolButton()
        open_btn.setText("\U0001f4c2")
        open_btn.setToolTip(t('add_game.open_folder'))
        open_btn.setFixedSize(_btn, _btn)
        lock_min_size(open_btn, _btn, _btn,
                      policy_h=QSizePolicy.Policy.Fixed,
                      policy_v=QSizePolicy.Policy.Fixed)
        open_btn.clicked.connect(self._open_folder)

        rm_btn = QToolButton()
        rm_btn.setText("\u2715")
        rm_btn.setToolTip(t('add_game.remove_path'))
        rm_btn.setFixedSize(_btn, _btn)
        lock_min_size(rm_btn, _btn, _btn,
                      policy_h=QSizePolicy.Policy.Fixed,
                      policy_v=QSizePolicy.Policy.Fixed)
        rm_btn.clicked.connect(lambda: self.remove_requested.emit(self._path))

        row.addWidget(self.checkbox)
        row.addWidget(path_lbl, 1)
        if version_lbl is not None:
            row.addWidget(version_lbl)
        row.addWidget(info_lbl)
        row.addWidget(open_btn)
        row.addWidget(rm_btn)
        # Floor so checkbox + truncated path + size + open/✕ stay reachable.
        self.setMinimumWidth(scaled(280, self, min_px=240))
        outer.addLayout(row)

        # What Save will do with this folder (a version was switched to; see
        # set_note) - hidden until there is something to say.
        self._note_lbl = QLabel("")
        self._note_lbl.setObjectName("path_row_note")
        self._note_lbl.setWordWrap(True)
        self._note_lbl.setVisible(False)
        outer.addWidget(self._note_lbl)

        # File browser (collapsible) — shows individual files for exclusion
        from ui.widgets.file_list_widget import FileListWidget
        self.file_list = FileListWidget(self._path, game_id=self._game_id)

        # Restore any previously saved file exclusions for this path
        if self._game_id:
            try:
                from core.config_manager import get_config as _gc
                saved = _gc().get("auto_scan_excluded_files", {}).get(self._game_id, {})
                if self._path in saved:
                    self.file_list.set_excluded_files(set(saved[self._path]))
            except Exception:
                pass
        outer.addWidget(self.file_list)
        # (a file ticked or unticked changes what the backup holds: the size and count beside the path follow)
        self.file_list.selection_changed.connect(self._refresh_size)
        if self.file_list.get_excluded_files():
            self._refresh_size()
        # The path's own tick governs its files — see
        # FileListWidget.set_selectable for why they follow rather than stay
        # independently editable.
        self.checkbox.toggled.connect(self._on_path_toggled)
        self._on_path_toggled(self.checkbox.isChecked())

    def _on_path_toggled(self, checked: bool) -> None:
        if self.file_list is not None:
            try:
                self.file_list.set_selectable(bool(checked))
            except RuntimeError:
                pass

    def refresh_files(self) -> None:
        """Re-read this path's file exclusions from the store and redraw."""
        if self.file_list is not None:
            try:
                self.file_list.refresh_from_store()
            except RuntimeError:
                pass
        self._refresh_size()

    def is_checked(self) -> bool:
        """Return whether this path is checked."""
        return self.checkbox.isChecked()

    def set_checked(self, checked: bool):
        """Set the checkbox state."""
        self.checkbox.setChecked(checked)

    def get_path(self) -> str:
        """Get the path string."""
        return self._path

    def _open_folder(self):
        from core.registry_saves import is_registry_path, open_in_regedit
        if is_registry_path(self._path):
            open_in_regedit(self._path)
            return
        target = Path(self._path)
        if not target.exists():
            information_window_modal(self, t('add_game.folder_not_found'),
                t('add_game.folder_not_exist', path=self._path))
            return
        open_in_file_manager(target)


