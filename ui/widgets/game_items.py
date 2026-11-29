"""
SaveSync - Library game items (grid card + list row) and their helpers.

Extracted verbatim from ui/pages/library_page.py: the status/display
helpers, image-cache lookup, save-folder open helpers, the shared
_GameItemMixin (manual drag, context menu, playing badge) and the GameCard/
GameRow widgets. Pure move — no behavior change. The mixin MUST stay first
in the MRO of both classes so its Qt virtual handlers win over QWidget's.
"""
import logging
import os
from collections import OrderedDict
from pathlib import Path
from typing import Optional

from PySide6.QtCore import Qt, QTimer, Signal, QPoint, QObject, QSize, QRectF, QEvent
from PySide6.QtGui import QCursor, QIcon, QPixmap, QColor, QPainter, QImageReader, QRegion
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QFrame, QMenu, QApplication, QGraphicsOpacityEffect, QSizePolicy,
)

from core.library import GameEntry, get_library
from core.config_manager import get_config
from i18n import t
from ui.exe_icon import show_exe_icon
from ui.helpers import (display_scale, load_pixmap_any as _load_pixmap_any,
                        lock_min_size, open_in_file_manager, scaled,
                        scaled_for_screen)
from ui.styles.theme import palette, ThemedMixin
from ui.widgets.library_drag import _active_drag, DragProxy
from ui.widgets.marquee_label import MarqueeLabel
from ui.widgets.library_folders import (FolderRow, _clean_tag_display,
                                        _ensure_children_field,
                                        _flatten_folders,
                                        _get_folder_color_by_path,
                                        _hex_to_rgb)
from ui.widgets.rating import StarRating

logger = logging.getLogger(__name__)

# Design footprint at 96 DPI — ``library_card_size`` scales with logical DPI.
_CARD_W0, _CARD_H0 = 186, 240


def library_card_size(host=None) -> tuple[int, int]:
    """Library grid card size for the current screen DPI."""
    return scaled(_CARD_W0, host), scaled(_CARD_H0, host)


_IMG_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".ico", ".avif"}

STATUS_ICONS  = {"synced":"✓","pending":"⟳","conflict":"⚠","local_only":"💾","cloud_only":"☁","no_saves":"—","provisional":"◌","ambiguous":"❔","review_pending":"🔍","details":"≠","playing":"▶"}

# Each sort criterion's own "natural" direction — what its underlying
# comparison already produces before any user-chosen reversal. Newest/most
# first for anything date- or amount-based; alphabetical for name; a fixed
# severity order for status. Used both as the default shown when a
# criterion is first selected and as the pivot _sort_games reverses against.
_STATUS_PALETTE_KEY = {
    "synced": "success", "pending": "warning", "conflict": "error",
    "local_only": "info", "cloud_only": "cloud", "no_saves": "text_hint",
    "provisional": "provisional",
    # Same family as "provisional" — restorable, held back from cloud
    # upload — but for a different reason (see _display_sync_status).
    "ambiguous": "warning",
    # Same family too — a regression/unbacked warning was pending when
    # SOME of this game's recent backups were captured, so they're sitting
    # there unverified (see BackupManager.has_notif_gated_backups). Same
    # "warning" color as ambiguous: both need the player to actually look,
    # not just a quieter "provisional" note.
    "review_pending": "warning",
    # Not a sync state either, and no warning: another PC has different values for this game's details (see
    # _display_sync_status) - the quieter colour of "provisional", something to look at when there is time.
    "details": "provisional",
    # Not a sync state: it REPLACES one for as long as a game is running.
    # See _display_sync_status.
    "playing": "accent",
}

def _status_color(status: str) -> str:
    """Return theme-aware color for a sync status."""
    key = _STATUS_PALETTE_KEY.get(status, "text_hint")
    return palette(key)

# The states "values not in sync" may stand in for: the calm ones. A conflict, saves to confirm or review, an identity
# to settle or a running game say more, and keep the badge.
_DETAILS_OVER = frozenset({"synced", "pending", "local_only", "cloud_only", "no_saves"})


def _display_sync_status(entry, playing: bool = False) -> str:
    """The badge's bucket (_sync_display_bucket), or "details" in place of a calm one while another PC has
    different values for the game's details and the player has not picked (core.config_sync.pending_details): the
    card's menu then offers the chip window to pick them."""
    status = _sync_display_bucket(entry, playing)
    if status in _DETAILS_OVER:
        try:
            from core.config_sync import pending_details
            if pending_details(entry):
                return "details"
        except Exception:
            pass
    return status


def _sync_display_bucket(entry, playing: bool = False) -> str:
    """Sync-status bucket for display purposes (card badge, filters, sort).

    *playing* wins over everything. While a game is running the sync status
    is not actionable — a sync cannot run against saves the game has open,
    and mark_played() flips a synced game to "pending" the moment it starts
    when its saves have changed since the last sync (and again when it
    exits), so the card sat there reading "Sync in attesa" for the whole
    session about work that was deliberately not being done. It goes back to the
    real state the moment the game exits, which is also when the sync it was
    talking about actually happens.
    Filters and sorting do NOT pass this: "playing" is a thing the card
    shows, not a bucket a game belongs to.

    "ambiguous" wins over everything but "playing" — a name-similarity
    match still hasn't settled which library entry this game even IS
    (see main_window's _identity_still_ambiguous /
    BackupManager.has_identity_pending_backups), which matters more than
    whatever sync_status the auto-picked entry happens to carry.

    "review_pending" wins next, for a game WITH confirmed save_paths — a
    regression/unbacked warning was pending when at least one of its
    recent backups was captured (see
    BackupManager.has_notif_gated_backups), so something in its history
    is still unverified. Read from the backup entries themselves, not the
    live overlay's own in-memory pending state, so this keeps showing
    even for a game the player never relaunched to actually see the
    warning — that in-memory state answers "is a prompt on screen right
    now", not "is there something here worth looking at."

    Otherwise identical to entry.sync_status/"local_only" whenever the
    game has confirmed save_paths. When it doesn't, "no_saves" is
    upgraded to "provisional" if live tracking has already produced at
    least one provisional (pre-confirmation) backup for this game —
    there IS restorable data, the user just hasn't confirmed which paths
    to keep. A genuinely untouched game (nothing detected at all) still
    reads "no_saves".
    """
    if playing:
        return "playing"
    try:
        from core.backup import get_backup_manager
        bm = get_backup_manager()
        if bm.has_identity_pending_backups(entry.id):
            return "ambiguous"
    except Exception:
        bm = None
    if entry.save_paths:
        try:
            if bm is not None and bm.has_notif_gated_backups(entry.id):
                return "review_pending"
        except Exception:
            pass
        return entry.sync_status or "local_only"
    try:
        from core.backup import get_backup_manager
        for b in get_backup_manager().get_backups_for_game(entry.id):
            if (b.cloud_metadata or {}).get("pre_confirmation"):
                return "provisional"
    except Exception:
        pass
    return "no_saves"

def _has_unsynced_details(entry) -> bool:
    """Another PC has different values for *entry*'s details, not picked yet (whatever the badge shows)."""
    try:
        from core.config_sync import pending_details
        return bool(pending_details(entry))
    except Exception:
        return False


PLACEHOLDER_ICON = "🎮"


def _show_placeholder(label: QLabel, entry: GameEntry, size: int) -> None:
    """What a cover slot shows when the game has no cover image: the icon of
    its own program at *size* (logical px), or the controller glyph when the
    program has none. Replaces whatever the label showed before."""
    show_exe_icon(label, entry.exe_path or "", size, PLACEHOLDER_ICON,
                  display_scale())


def _fmt_dt(iso: Optional[str]) -> str:
    if not iso: return t("library.never")
    from core import to_local_dt
    from i18n import format_dt
    dt = to_local_dt(iso)
    if dt is None: return iso
    return format_dt(dt, "%d %b %Y")  # i18n-ignore (CSS / date format)


def _fmt_dt_short(iso: Optional[str]) -> str:
    """Like _fmt_dt but includes the time — used for 'when was the last
    session launched' hover text."""
    if not iso: return t("library.never")
    from core import to_local_dt
    from i18n import format_dt
    dt = to_local_dt(iso)
    if dt is None: return iso
    return format_dt(dt, "%d %b %H:%M")


def _session_hover(entry: GameEntry, font_size: str) -> tuple[str, str]:
    """Hover (text, style) for a playtime label: the most recent session's
    duration. Empty strings when there is no recorded session (no swap)."""
    if entry.last_session_seconds <= 0:
        return "", ""
    txt = f"▶ {t('library.last_session')}: {entry.get_last_session_formatted()}"
    return txt, f"color:{palette('accent')};font-size:{font_size};background:transparent;"


def _sync_hover(entry: GameEntry, font_size: str) -> tuple[str, str]:
    """Hover (text, style) for a sync-status label: when the game was last
    synced. Empty strings when it never synced (no swap)."""
    if not entry.last_synced:
        return "", ""
    txt = f"☁ {t('library.last_synced')}: {_fmt_dt_short(entry.last_synced)}"
    return txt, f"color:{palette('accent')};font-size:{font_size};font-weight:500;background:transparent;"


def _icon_cache_dirs(entry: GameEntry) -> list[Path]:
    """Cache folders that may hold this game's images: the game's own
    USER_DATA_DIR/icons/<folder> plus the stored icon's parent when that
    differs (handles name-changed games)."""
    from core.constants import USER_DATA_DIR, get_install_folder_name
    game_folder = get_install_folder_name(entry.exe_path or "", entry.name, entry.id, entry.computed_folder_name)
    dirs = [USER_DATA_DIR / "icons" / game_folder]
    if entry.icon_path:
        icon_cache = Path(entry.icon_path).parent
        if icon_cache not in dirs and icon_cache.parent == USER_DATA_DIR / "icons":
            dirs.append(icon_cache)
    return dirs


def _cache_image_files(entry: GameEntry) -> set[str]:
    """Lowercased paths of every image currently inside the game's icon-cache
    folder(s) — a cheap listing GameCard uses on hover to detect images added
    since the last full scan."""
    found: set[str] = set()
    for d in _icon_cache_dirs(entry):
        try:
            if d.exists():
                for f in d.iterdir():
                    if f.is_file() and f.suffix.lower() in _IMG_EXTS:
                        found.add(str(f).lower())
        except OSError:
            pass
    return found


def _find_all_game_images(entry: GameEntry) -> list[str]:
    """Search near exe_path for ALL image files that look like game covers.
    Returns a list of paths sorted by relevance (best match first)."""
    results: list[str] = []
    # If a user-set icon exists, put it first.
    # Resolve stale refs: compression may have renamed .png → .jpg.
    _icon = entry.icon_path
    if _icon and not Path(_icon).exists():
        _jpg_alt = Path(_icon).with_suffix(".jpg")
        if _jpg_alt.exists():
            _icon = str(_jpg_alt)
    if _icon and Path(_icon).exists():
        results.append(_icon)

    # Icon-cache folder(s) — scanned regardless of exe_path so images dropped
    # into the cache show up even for entries with no executable set.
    seen_lower = {p.lower() for p in results}
    for cache_dir in _icon_cache_dirs(entry):
        try:
            if not cache_dir.exists():
                continue
            for f in cache_dir.iterdir():
                if f.is_file() and f.suffix.lower() in _IMG_EXTS:
                    fp = str(f)
                    if fp.lower() in seen_lower:
                        continue
                    seen_lower.add(fp.lower())
                    results.append(fp)
        except OSError:
            pass

    if not entry.exe_path:
        return results

    root = Path(entry.exe_path).parent
    candidates: list[tuple[int, Path]] = []
    try:
        if root.exists():
            for f in root.iterdir():
                if f.suffix.lower() not in _IMG_EXTS:
                    continue
                if _icon and str(f) == _icon:
                    continue
                name = f.stem.lower()
                game_slug = "".join(c for c in entry.name.lower() if c.isalnum())
                score = 0
                if game_slug and game_slug in name.replace(" ", ""):
                    score += 50
                for kw in ("cover", "art", "banner", "poster", "header", "capsule", "box"):
                    if kw in name:
                        score += 20
                try:
                    if f.stat().st_size > 5000:
                        score += 5
                except OSError:
                    pass
                candidates.append((score, f))
    except (PermissionError, OSError) as e:
        logger.debug(f"Could not scan for game images near {entry.exe_path}: {e}")
    if candidates:
        candidates.sort(key=lambda x: x[0], reverse=True)
        for _, f in candidates:
            fp = str(f)
            if fp.lower() not in seen_lower:
                seen_lower.add(fp.lower())
                results.append(fp)
    return results


def _find_game_image(entry: GameEntry) -> Optional[str]:
    """Search near exe_path for the best image file that looks like a game cover."""
    images = _find_all_game_images(entry)
    return images[0] if images else None


# ── Cover framing ─────────────────────────────────────────────────────────────
# cover_focus carries the whole framing, as a plain string so it round-trips
# through the library JSON untouched and every _make_pixmap call site keeps
# working unchanged:
#   "center", "top-left", …   the 3x3 grid (what every existing entry has)
#   "custom:<mode>:<zoom>:<x>:<y>"
#       mode  cover | fit | stretch   zoom  ≥ 1.0
#       x, y  0..1 — where the visible window sits (0.5 = centred), the same
#             axis the 3x3 grid samples at 0 / 0.5 / 1.
COVER_MODES = ("cover", "fit", "stretch")
_FOCUS_AXIS = {"left": 0.0, "top": 0.0, "center": 0.5, "right": 1.0, "bottom": 1.0}


def parse_cover_focus(focus: Optional[str]) -> tuple[str, float, float, float]:
    """(mode, zoom, x, y) for any focus string, past or present.

    Total by design: entries written before custom framing existed, and
    anything corrupted, fall back to the plain centred cover rather than
    raising in the middle of painting a card.
    """
    text = (focus or "center").strip()
    if text.lower().startswith("custom:"):
        parts = text.split(":")
        try:
            mode = parts[1].strip().lower()
            if mode not in COVER_MODES:
                mode = "cover"
            zoom = max(0.1, min(8.0, float(parts[2])))
            x = max(0.0, min(1.0, float(parts[3])))
            y = max(0.0, min(1.0, float(parts[4])))
            return mode, zoom, x, y
        except (IndexError, ValueError, TypeError):
            return "cover", 1.0, 0.5, 0.5
    # 3x3 grid: "top-left", "center-right", … — each half names one axis.
    x = y = 0.5
    for token in text.lower().split("-"):
        if token in ("left", "right"):
            x = _FOCUS_AXIS[token]
        elif token in ("top", "bottom"):
            y = _FOCUS_AXIS[token]
    return "cover", 1.0, x, y


def format_cover_focus(mode: str, zoom: float, x: float, y: float) -> str:
    """Serialize a custom framing back into cover_focus."""
    mode = mode if mode in COVER_MODES else "cover"
    return f"custom:{mode}:{zoom:.3f}:{x:.4f}:{y:.4f}"


def render_cover(px: QPixmap, w: int, h: int, focus: Optional[str] = "center",
                 dpr: float = 1.0) -> QPixmap:
    """Frame *px* into a w×h cover according to *focus*.

    One path for all three modes — they differ only in how the source is
    scaled, never in how it is positioned:
      cover    fill the frame, overflow cropped (the historical behaviour)
      fit      whole image visible, letterboxed
      stretch  distorted to fill exactly
    Position comes from (x, y): with the image larger than the frame it
    chooses which part shows, with it smaller it chooses where it sits.

    *w* and *h* are Qt's coordinates — the size the cover will occupy. The
    pixmap is built *dpr* times that in real pixels and told so, which is
    what lets it be drawn one pixel to one pixel instead of stretched.
    """
    mode, zoom, x, y = parse_cover_focus(focus)
    dpr = max(1.0, float(dpr or 1.0))
    # Everything below is in real pixels; only the size stamped on the result
    # is in Qt's.
    pw, ph = max(1, int(round(w * dpr))), max(1, int(round(h * dpr)))
    tw = max(1, int(round(pw * zoom)))
    th = max(1, int(round(ph * zoom)))
    aspect = {
        "cover": Qt.AspectRatioMode.KeepAspectRatioByExpanding,
        "fit": Qt.AspectRatioMode.KeepAspectRatio,
        "stretch": Qt.AspectRatioMode.IgnoreAspectRatio,
    }[mode]
    scaled = px.scaled(tw, th, aspect, Qt.TransformationMode.SmoothTransformation)

    canvas = QPixmap(pw, ph)
    canvas.fill(Qt.GlobalColor.transparent)
    painter = QPainter(canvas)
    try:
        # int() truncates toward zero, which reproduces the old
        # `extra // 2` / `extra` crop offsets exactly for the 3x3 values.
        dx = int((pw - scaled.width()) * x)
        dy = int((ph - scaled.height()) * y)
        painter.drawPixmap(dx, dy, scaled)
    finally:
        painter.end()
    canvas.setDevicePixelRatio(dpr)
    return canvas


# Covers are decoded on the GUI thread, once per card, every time the library
# rebuilds — so both halves of that cost are worth cutting.
_COVER_CACHE: "OrderedDict[tuple, QPixmap]" = OrderedDict()
_COVER_CACHE_MAX = 192          # ~a page of cards in both view modes, plus slack
# …but a cover on a scaled display is that scale SQUARED in bytes, so the
# count comes down to keep the memory where it was. Never below a page of
# cards, which is what the cache exists to hold.
_COVER_CACHE_MIN = 48


def _cover_cache_max(dpr: float) -> int:
    scale = max(1.0, float(dpr or 1.0)) ** 2
    return max(_COVER_CACHE_MIN, int(_COVER_CACHE_MAX / scale))


def trim_cover_cache() -> None:
    """Release the rendered-cover cache when the library is not in view.

    A page of covers is tens of MB held for the whole session once rendered;
    the cache only earns its keep while the library is on screen (rebuilds,
    view toggles, search typing). Leaving the page frees it — the next visit
    re-renders from the on-disk cover in the same chunked, covered pass that
    the first visit always used."""
    _COVER_CACHE.clear()

# Above this many source pixels, decoding the file at full resolution costs
# more than asking the decoder for a smaller image. BELOW it the reverse is
# true — the reader's own overhead (header parse, non-native scaling) makes
# small files several times slower that way — which is why this is a
# threshold and not an always-on optimisation. Measured crossover sits
# between 2 and 8 megapixels.
_BIG_IMAGE_PIXELS = 4_000_000


# How much detail to keep beyond what the render strictly needs. The final
# step is a smooth downscale, which wants more source than target to look
# good. Measured on a cover full of text and thin rules — the content that
# actually shows the damage, unlike a gradient:
#   margin 1: mean error 9/255, peaks at 50, visibly pixelated
#   margin 2: mean 3.9, peaks at 28
#   margin 4: mean 1.4, peaks at 15 — indistinguishable, and still 2-3.5x
#             faster than decoding the file at full resolution
_COVER_DETAIL_MARGIN = 4


def _load_cover_source(path: str, need_w: int, need_h: int) -> QPixmap:
    """Decode *path* cheaply, at a size that still comfortably covers
    need_w × need_h.

    A 4000x6000 cover is 24 million pixels on its way to a 186x240 card. Qt's
    JPEG/PNG readers can produce a reduced image directly; for JPEG a
    power-of-two reduction is what libjpeg does natively, so the size asked
    for is always src/2, /4 or /8 rather than an exact fit.

    *need_w/need_h* are what render_cover will actually scale to — which is
    the card size TIMES the framing zoom, up to 8x. Reducing against the card
    size alone left a zoomed-in cover being blown back up from a thumbnail,
    which is what made them look pixelated.
    """
    floor_w = max(1, need_w) * _COVER_DETAIL_MARGIN
    floor_h = max(1, need_h) * _COVER_DETAIL_MARGIN
    try:
        reader = QImageReader(path)
        reader.setAutoTransform(True)
        src = reader.size()
        if (src.isValid() and src.width() > 0
                and src.width() * src.height() > _BIG_IMAGE_PIXELS):
            sw, sh, shift = src.width(), src.height(), 0
            while shift < 3 and sw // 2 >= floor_w and sh // 2 >= floor_h:
                sw //= 2
                sh //= 2
                shift += 1
            if shift:
                reader.setScaledSize(QSize(sw, sh))
                img = reader.read()
                if not img.isNull():
                    return QPixmap.fromImage(img)
    except Exception as e:
        logger.debug(f"Reduced-size decode failed for '{path}': {e}")
    # Small image, unsupported format, or the reader failed — the plain path
    # also carries the PIL fallback (AVIF and friends).
    return _load_pixmap_any(path)


def _make_pixmap(path: Optional[str], w: int, h: int, focus: str = "center") -> Optional[QPixmap]:
    if not path:
        return None
    try:
        # Keyed on mtime and size too: an edited or replaced cover file must
        # not keep serving the old render.
        # The screen's scale belongs in the key: the same cover at the same
        # size is a different number of real pixels on a scaled display, and
        # serving the smaller one would put the pixelation straight back.
        dpr = display_scale()
        try:
            st = os.stat(path)
            key = (path, st.st_mtime_ns, st.st_size, w, h, focus, dpr)
        except OSError:
            key = None
        if key is not None:
            hit = _COVER_CACHE.get(key)
            if hit is not None:
                _COVER_CACHE.move_to_end(key)
                return hit

        # render_cover scales to the card size times the framing zoom AND the
        # screen's scale, so the decode has to be told that size — asking for
        # the card size alone is what left a cover being blown back up.
        _mode, _zoom, _x, _y = parse_cover_focus(focus)
        _z = max(1.0, _zoom) * dpr
        px = _load_cover_source(path, int(round(w * _z)), int(round(h * _z)))
        if px.isNull():
            logger.debug(f"Pixmap load returned null for path: {path}")
            return None
        out = render_cover(px, w, h, focus, dpr)
        if key is not None and out is not None:
            _COVER_CACHE[key] = out
            while len(_COVER_CACHE) > _cover_cache_max(dpr):
                _COVER_CACHE.popitem(last=False)
        return out
    except Exception as e:
        logger.debug(f"Pixmap load failed for path '{path}': {e}")
        return None


def _resolve_save_folder_targets(entry: GameEntry) -> list:
    """The game's registered save paths as openable targets — existing
    folders (a file path resolves to its parent) plus virtual registry
    entries kept as their ``registry:`` strings (opened in regedit).
    Duplicates (case-insensitive) collapse, original order is kept."""
    from core.registry_saves import is_registry_path, registry_key_exists
    targets: list = []
    seen: set[str] = set()
    for sp in entry.save_paths:
        if is_registry_path(sp):
            key = sp.lower()
            if key in seen or not registry_key_exists(sp):
                continue
            seen.add(key)
            targets.append(sp)
            continue
        p = Path(sp)
        target = p if p.is_dir() else p.parent
        key = str(target).lower()
        if key in seen or not target.exists():
            continue
        seen.add(key)
        targets.append(target)
    return targets


def _open_save_target(target):
    from core.registry_saves import is_registry_path, open_in_regedit
    if is_registry_path(str(target)):
        open_in_regedit(str(target))
    else:
        open_in_file_manager(target)


def _populate_save_folder_menu(menu: QMenu, targets: list) -> None:
    """Fill *menu* with one entry per save target (short two-segment label,
    full path as tooltip; registry keys open in regedit). Shared by the
    context-menu SUBMENU and the standalone chooser popup."""
    from core.registry_saves import is_registry_path, registry_display
    menu.setToolTipsVisible(True)   # short labels — full path shown on hover
    for target in targets:
        if is_registry_path(str(target)):
            disp = registry_display(str(target))
            short = "\\".join(disp.split("\\")[-2:])
            action = menu.addAction(f"🗝  {short}")
            action.setToolTip(disp)
        else:
            parts = target.parts
            short = str(Path(*parts[-2:])) if len(parts) >= 2 else str(target)
            action = menu.addAction(f"📂  {short}")
            action.setToolTip(str(target))
        action.triggered.connect(lambda checked=False, p=target: _open_save_target(p))




def _web_search_game_dialog(item: QWidget, game_id: str):
    """Context-menu "web search": open the edit dialog pre-armed with a web
    search, then refresh *item* (a GameCard or GameRow) when it closes."""
    from ui.dialogs.add_game_dialog import AddGameDialog

    entry = get_library().get_by_id(game_id)
    if not entry:
        return
    host = item.window()
    if host is not None and hasattr(host, "resurrect_shelved_add_for_entry"):
        existing = host.resurrect_shelved_add_for_entry(game_id)
        if existing is not None:
            # Same card already shelved — reopen it; start search only if idle.
            try:
                if not existing._has_shelvable_work():
                    QTimer.singleShot(200, existing._web_search)
            except RuntimeError:
                pass
            return
    dialog = AddGameDialog(entry=entry, parent=host)
    if host is not None and hasattr(host, "_wire_add_game_shelve"):
        host._wire_add_game_shelve(dialog)

    def _refresh_after_close(_result: int = 0):
        refreshed = get_library().get_by_id(game_id)
        if refreshed:
            item.refresh(refreshed)

    dialog.finished.connect(_refresh_after_close)

    def _start_search_when_ready():
        if getattr(dialog, "_ui_ready", False):
            dialog._web_search()
        else:
            QTimer.singleShot(50, _start_search_when_ready)

    # show_and_build — shell immediately; search after sections+populate.
    dialog.show_and_build()
    QTimer.singleShot(200, _start_search_when_ready)


# ── Game Card (grid view) ─────────────────────────────────────────────────────

class _PlaytimeLabel(QLabel, ThemedMixin):
    """Card playtime label with a hover effect: shows total playtime
    normally and the most recent session's duration while hovered.

    Geometry is owned by ``_PlayRatingStrip`` so hover can widen over the
    stars without a layout jump. Only the TEXT swap happens here — colours
    live in the QSS under ``#playtime_lbl``.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("playtime_lbl")
        self._normal_text = ""
        self._hover_text = ""
        self._hovering = False
        self._on_hover = None   # callback(bool) → strip relayout

    def set_entry(self, entry: GameEntry):
        total = entry.get_playtime_formatted()
        self._normal_text = f"🕐 {total}" if entry.playtime_seconds > 0 else ""
        if entry.last_session_seconds > 0:
            session = entry.get_last_session_formatted()
            launched = _fmt_dt_short(entry.last_played)
            # Hover shows the most recent session's duration AND when it was
            # launched. The tooltip popup is intentionally dropped — the
            # in-place text swap already conveys this.
            self._hover_text = f"▶ {session} · {launched}"
        else:
            self._hover_text = ""
        self.setToolTip("")
        # Drives #playtime_lbl[hasHover="1"]:hover — without a session to show,
        # the text stays put on hover, so the colour must stay put too.
        has_hover = "1" if (self._hover_text and self._normal_text) else "0"
        if self.property("hasHover") != has_hover:
            self.setProperty("hasHover", has_hover)
            self.style().unpolish(self)
            self.style().polish(self)
        self._apply(self._hovering)

    def hover_text(self) -> str:
        return self._hover_text if (self._hover_text and self._normal_text) else ""

    def _apply(self, hovering: bool):
        self._hovering = hovering
        if hovering and self._hover_text and self._normal_text:
            text = self._hover_text
        else:
            text = self._normal_text
        if text:
            fm = self.fontMetrics()
            text = fm.elidedText(
                text, Qt.TextElideMode.ElideRight, max(self.width(), 40))
        self.setText(text)

    def refresh_styles(self):
        super().refresh_styles()
        self._apply(self._hovering)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._apply(self._hovering)

    def enterEvent(self, event):
        super().enterEvent(event)
        self._apply(True)
        if self._on_hover:
            self._on_hover(True)

    def leaveEvent(self, event):
        super().leaveEvent(event)
        self._apply(False)
        if self._on_hover:
            self._on_hover(False)


class _PlayRatingStrip(QWidget):
    """Playtime left, rating flush to the right — no layout jump on hover.

    On hover the playtime label widens only as far as its text needs. The
    rating stays pinned to the right edge; a mask hides only the overlap so
    yellow stars do not show through under the text. No opaque fill.
    """

    def __init__(self, entry: GameEntry, parent=None):
        super().__init__(parent)
        self.setFixedHeight(scaled(16, self))
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._playtime = _PlaytimeLabel(self)
        self._playtime.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self._playtime.set_entry(entry)
        self._playtime._on_hover = self._on_play_hover
        self._rating = StarRating(entry.average_rating(),
                                  star_size=10, font_size=10, parent=self)
        self._gap = 6
        # Fixed natural width — never reuse a clipped geometry width.
        self._rating_w = max(self._rating.sizeHint().width(), 1)

    @property
    def playtime_lbl(self) -> _PlaytimeLabel:
        return self._playtime

    @property
    def rating(self) -> StarRating:
        return self._rating

    def set_rating(self, value: float):
        """Set the rating AND reposition immediately.

        The rating is absolute-positioned (setGeometry), not layout-managed,
        so its own updateGeometry()/update() calls on a text change (e.g.
        unrated "—" to a real number, which is wider) do nothing on their
        own — _place() only otherwise runs from resizeEvent or a playtime
        hover. Without this, going from no rating to a number left the
        widget at its old, narrower box until the next incidental resize or
        hover recalculated it, showing the new number briefly misplaced.
        """
        self._rating.set_value(value)
        self._place()

    def _on_play_hover(self, _hovering: bool):
        self._place()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._place()

    def _place(self):
        rw = max(self._rating_w, self._rating.sizeHint().width(), 1)
        self._rating_w = rw
        rh = self.height()
        w = self.width()
        # Rating pinned to the right edge — geometry never shifts on hover.
        rx = max(0, w - rw)
        self._rating.setGeometry(rx, 0, min(rw, w), rh)
        hover = self._playtime._hovering and self._playtime.hover_text()
        if hover:
            fm = self._playtime.fontMetrics()
            need = fm.horizontalAdvance(self._playtime.hover_text()) + 4
            pw = min(max(need, 1), w)
            self._playtime.setGeometry(0, 0, pw, rh)
            # Hide only the part of the rating under the text.
            under = max(0, min(rw, pw - rx))
            if under >= rw:
                self._rating.setMask(QRegion())          # fully covered
            elif under > 0:
                self._rating.setMask(QRegion(under, 0, rw - under, rh))
            else:
                self._rating.clearMask()
            self._playtime.raise_()
        else:
            self._rating.clearMask()
            pw = max(0, w - rw - self._gap)
            self._playtime.setGeometry(0, 0, pw, rh)
            self._rating.raise_()
        self._playtime._apply(self._playtime._hovering)


class _HoverSwapLabel(QLabel, ThemedMixin):
    """QLabel that swaps to an alternate text/style while hovered and
    restores its normal text/style on leave — an in-place hover effect with
    no tooltip popup. Used for the card sync-status label and the list-view
    playtime label."""

    def __init__(self, parent=None, hold_width: bool = False):
        """*hold_width*: the hover text never asks the layout for more room than the normal one holds - it takes
        what is free beside it, and when that is not enough it turns to its short form (then "…"). Without it a
        longer hover text widened the label and pushed everything after it in the row (the list view's playtime:
        status, play button and the rest slid right while the pointer was on it)."""
        super().__init__(parent)
        self._normal_text = ""
        self._normal_style = ""
        self._hover_text = ""
        self._hover_style = ""
        self._hover_short = ""
        self._hovering = False
        self._hold_width = hold_width

    def set_texts(self, normal_text: str, normal_style: str,
                  hover_text: str = "", hover_style: str = "", hover_short: str = ""):
        self._normal_text = normal_text
        self._normal_style = normal_style
        self._hover_text = hover_text
        self._hover_style = hover_style or normal_style
        self._hover_short = hover_short
        if self._hold_width:
            # the least it takes is the normal text's width - measured in the normal style (its font size)
            self.setStyleSheet(normal_style)
            self.ensurePolished()
            self.setMinimumWidth(self.fontMetrics().horizontalAdvance(normal_text) + 2 if normal_text else 0)
        self._apply(self._hovering)

    def _apply(self, hovering: bool):
        self._hovering = hovering
        if hovering and self._hover_text:
            self.setText(self._hover_text)
            self.setStyleSheet(self._hover_style)
            if self._hold_width:
                # (the row lays the longer text out first - now, not at the next turn of the event loop, or the
                # fit would read the old width - then it is fitted to the room it got)
                host = self.parentWidget()
                if host is not None and host.layout() is not None:
                    host.layout().activate()
                self._fit_hover()
        else:
            self.setText(self._normal_text)
            self.setStyleSheet(self._normal_style)

    def _fit_hover(self):
        """While hovered with *hold_width*: the hover text if it fits the label's width, else its short form,
        else that cut short with "…"."""
        try:
            if not (self._hovering and self._hover_text):
                return
            fm = self.fontMetrics()
            # (the label's own room: given its size hint, the text is exactly as wide - no margin taken off)
            room = self.contentsRect().width() + 1
            for text in (self._hover_text, self._hover_short):
                if text and fm.horizontalAdvance(text) <= room:
                    if self.text() != text:
                        self.setText(text)
                    return
            text = fm.elidedText(self._hover_short or self._hover_text, Qt.TextElideMode.ElideRight,
                                 max(0, self.contentsRect().width()))
            if self.text() != text:
                self.setText(text)
        except RuntimeError:
            pass                    # (the row went while the fit was queued)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._hold_width and self._hovering and self._hover_text:
            self._fit_hover()

    def enterEvent(self, event):
        super().enterEvent(event)
        self._apply(True)

    def leaveEvent(self, event):
        super().leaveEvent(event)
        self._apply(False)


class _GameItemMixin:
    """Behaviour shared by GameCard (grid view) and GameRow (list view):
    manual drag to folders, the full context menu with its actions, and
    the playing-badge toggle. Both classes provide the attributes and
    signals the mixin relies on (_entry, detail_requested,
    backup_requested, …) — keeping ONE copy prevents the drift that
    once broke web-search in the list view only."""

    def _show_context_menu(self, anchor):
        self._show_context_menu_at(anchor.mapToGlobal(anchor.rect().bottomLeft()))

    def contextMenuEvent(self, event):
        self._show_context_menu_at(event.globalPos())

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_start = event.pos()
            self._dragging = False
            if not getattr(self, "_drag_cleanup_armed", False):
                self._drag_cleanup_armed = True
                self.destroyed.connect(self._cancel_drag)
        super().mousePressEvent(event)

    def _cancel_drag(self, *_):
        """Abort a drag whose source widget died mid-drag (a library refresh
        or rebuild can delete the card while the mouse is held). Without this
        the floating ghost stayed on screen forever — the burn-in report —
        and the folder hover highlight stayed lit."""
        proxy = _active_drag.pop("proxy", None)
        if proxy is not None:
            try:
                proxy.hide()
                proxy.deleteLater()
            except RuntimeError:
                pass
        src = _active_drag.pop("source", None)
        if src is not None:
            try:
                src.setGraphicsEffect(None)
            except RuntimeError:
                pass
        _active_drag.clear()
        tree = self._find_folder_tree()
        if tree is not None:
            tree.clear_drag_hover()

    def mouseMoveEvent(self, event):
        # (a Not installed card is dragged too: a collection - a folder - may hold games not installed yet; its
        # folder is kept on its card beside the saves, see _finish_drag)
        if not (event.buttons() & Qt.MouseButton.LeftButton) or not getattr(self, '_drag_start', None):
            return
        if not self._dragging:
            if (event.pos() - self._drag_start).manhattanLength() < 15:
                return
            self._dragging = True
            # Stop any running slideshow and crossfade immediately on drag start
            try:
                self._slideshow_timer.stop()
                self._stop_cover_fade()
                self._dots_bar.setVisible(False)
                self._update_cover()
            except Exception:
                pass
            # A proxy already in _active_drag is ALWAYS stale here: a dead
            # source card (refresh mid-drag) could not run its own cleanup,
            # so the old ghost must not be left floating next to the new one.
            stale = _active_drag.get("proxy")
            if stale is not None:
                try:
                    stale.hide()
                    stale.deleteLater()
                except RuntimeError:
                    pass
            # Grab pixmap BEFORE dimming
            px = self.grab()
            # Dim original
            eff = QGraphicsOpacityEffect(self)
            eff.setOpacity(0.3)
            self.setGraphicsEffect(eff)
            top = self.window()
            tree = self._find_folder_tree()
            proxy = DragProxy(px, top, sidebar=tree)
            _active_drag.update({"game_id": self._entry.id, "proxy": proxy,
                                 "source": self, "offset": self._drag_start})
        gpos = event.globalPosition().toPoint()
        proxy = _active_drag.get("proxy")
        if proxy:
            top = self.window()
            offset = _active_drag.get("offset", QPoint(0, 0))
            proxy.move(top.mapFromGlobal(gpos) - offset)
            proxy.update_for_sidebar(gpos)
        tree = self._find_folder_tree()
        if tree:
            tree.update_drag_hover(gpos)

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return
        was_dragging = getattr(self, '_dragging', False)
        self._dragging = False
        if was_dragging:
            self._finish_drag(event.globalPosition().toPoint())
        elif getattr(self, '_drag_start', None) is not None:
            self.detail_requested.emit(self._entry.id)
        self._drag_start = None

    def _find_folder_tree(self):
        p = self._find_library_page()
        return p._folder_tree if p else None

    def _find_library_page(self):
        # Call-time import: library_page imports THIS module at load time,
        # so a top-level import here would be circular.
        from ui.pages.library_page import LibraryPage
        w = self.parentWidget()
        while w:
            if isinstance(w, LibraryPage):
                return w
            w = w.parentWidget()
        return None

    def _finish_drag(self, global_pos: QPoint):
        """End manual drag — check drop target and clean up."""
        proxy = _active_drag.pop("proxy", None)
        game_id = _active_drag.pop("game_id", "")
        _active_drag.clear()
        self.setGraphicsEffect(None)
        tree = self._find_folder_tree()
        if tree:
            tree.clear_drag_hover()
        if proxy:
            proxy.hide()
            proxy.deleteLater()
        widget_under = QApplication.widgetAt(global_pos)
        while widget_under:
            if isinstance(widget_under, FolderRow):
                from ui.widgets.library_folders import drop_target
                path = drop_target(widget_under._path)     # (a folder, or Installed: out of its folder; a view: nothing)
                if path is None:
                    break
                category = "" if path == "__all__" else path
                if getattr(self, "_archived", False):
                    # Not installed: no library entry - its folder is written on its card (the page knows where)
                    page = self._find_library_page()
                    if page is not None:
                        page.file_archived(game_id, category)
                    break
                lib = get_library()
                entry = lib.get_by_id(game_id)
                if entry:
                    entry.category = category
                    lib.update_game(entry)
                break
            widget_under = widget_under.parentWidget()

    def _show_context_menu_at(self, pos):
        self._build_context_menu().exec(pos)

    def _build_context_menu(self) -> QMenu:
        """Build the full context menu (split from exec for testability)."""
        menu = QMenu(self)
        menu.setStyleSheet(
            f"QMenu{{background:{palette('bg_card')};color:{palette('text')};"
            f"border:1px solid {palette('border_hover')};border-radius:6px;padding:4px;}}"
            f"QMenu::item{{padding:5px 14px;border-radius:4px;font-size:{scaled(11, self)}px;}}"
            f"QMenu::item:selected{{background:{palette('accent')};color:{palette('accent_text')};}}"
        )
        if getattr(self, "_archived", False):
            # Not installed: its card can be edited, filed in a folder (a collection may hold games not installed
            # yet), the game put back, or its archive deleted - the rest is a library game's.
            menu.addAction(t("library.edit"), lambda: self.detail_requested.emit(self._entry.id))
            menu.addAction(t("overlay.add_to_library"),
                           lambda: self.add_to_library_requested.emit(self._entry.id))
            menu.addSeparator()
            self._add_folder_submenu(menu)
            menu.addAction(t("library.delete_archived"),
                           lambda: self.remove_requested.emit(self._entry.id))
            return menu
        menu.addAction(t('library.details'),         lambda: self.detail_requested.emit(self._entry.id))
        menu.addAction(t("library.backup_now"),  lambda: self.backup_requested.emit(self._entry.id))
        menu.addAction(t("sync.sync_now"),       lambda: self.sync_requested.emit(self._entry.id))
        menu.addAction(t("library.restore"),     lambda: self.restore_requested.emit(self._entry.id))
        # Straight to the save editor for THIS game — the page's search step
        # is skipped, which is the point of coming from here.
        menu.addAction(t("cheats.menu"),         lambda: self.cheats_requested.emit(self._entry.id))
        if _display_sync_status(self._entry) in ("provisional", "ambiguous"):
            menu.addAction(t("library.review_provisional"),
                            lambda: self.review_provisional_requested.emit(self._entry.id))
        if _has_unsynced_details(self._entry):
            menu.addAction(t("library.review_details"),
                            lambda: self.review_details_requested.emit(self._entry.id))
        menu.addSeparator()
        self._add_folder_submenu(menu)
        menu.addAction(t("library.edit"),        lambda: self.edit_requested.emit(self._entry.id))
        menu.addAction(t("library.web_search"),  lambda: self._web_search_game(self._entry.id))
        menu.addAction(t("library.adjust_cover_focus"), lambda: self._show_cover_focus_dialog())
        # "Open save folder": with several targets the choice is a SUBMENU —
        # exec-ing a second popup from this menu's triggered handler left a
        # floating empty popup on Windows (nested popup during teardown).
        _targets = _resolve_save_folder_targets(self._entry)
        if len(_targets) > 1:
            # Explicit parent: the wrapper addMenu(str) returns can be
            # garbage-collected at method exit taking the C++ submenu with
            # it (empirically reproduced) — parenting to the menu keeps it
            # alive for the exec that happens in the caller.
            sub = QMenu(t("library.open_folder"), menu)
            sub.setStyleSheet(
                f"QMenu{{background:{palette('bg_card')};color:{palette('text')};"
                f"border:1px solid {palette('border_hover')};border-radius:6px;padding:4px;}}"
                f"QMenu::item{{padding:5px 14px;border-radius:4px;font-size:{scaled(11, self)}px;}}"
                f"QMenu::item:selected{{background:{palette('accent')};color:{palette('accent_text')};}}"
            )
            _populate_save_folder_menu(sub, _targets)
            menu.addMenu(sub)
        elif len(_targets) == 1:
            _t0 = _targets[0]
            menu.addAction(t("library.open_folder"),
                           lambda checked=False, p=_t0: _open_save_target(p))
        else:
            act = menu.addAction(t("library.open_folder"))
            act.setEnabled(False)
        menu.addSeparator()
        menu.addAction(t("library.remove"),      lambda: self.remove_requested.emit(self._entry.id))
        return menu

    def _add_folder_submenu(self, menu: QMenu):
        folders = get_config().get("library_folders", [])
        if not folders:
            return
        _ensure_children_field(folders)
        flat = _flatten_folders(folders)
        if not flat:
            return
        # Explicit parent + addMenu(QMenu): the wrapper addMenu(str) returns
        # can be GC'd once this method exits (empirically reproduced), and
        # exec happens later in the caller.
        sub = QMenu(t("library.move_to_folder"), menu)
        sub.setStyleSheet(
            f"QMenu{{background:{palette('bg_card')};color:{palette('text')};"
            f"border:1px solid {palette('border_hover')};border-radius:6px;padding:4px;}}"
            f"QMenu::item{{padding:5px 14px;border-radius:4px;font-size:{scaled(11, self)}px;}}"
            f"QMenu::item:selected{{background:{palette('accent')};color:{palette('accent_text')};}}"
        )
        menu.addMenu(sub)
        sub.addAction(t("library.no_folder"), lambda: self._set_folder(""))
        sub.addSeparator()
        for path, color_key, depth in flat:
            name = path.split("/")[-1]
            indent = "  " * depth
            px = QPixmap(12, 12)
            px.fill(QColor(palette(color_key)))
            sub.addAction(QIcon(px), f"{indent}{name}",
                          lambda p=path: self._set_folder(p))

    def _set_folder(self, folder_path: str):
        if getattr(self, "_archived", False):
            # Not installed: its folder goes on its card beside the saves (see LibraryPage.file_archived)
            page = self._find_library_page()
            if page is not None:
                page.file_archived(self._entry.id, folder_path)
            return
        lib = get_library()
        entry = lib.get_by_id(self._entry.id)
        if entry:
            entry.category = folder_path
            lib.update_game(entry)

    def _web_search_game(self, game_id: str):
        _web_search_game_dialog(self, game_id)

    def _show_cover_focus_dialog(self):
        """Show a dialog with a 3x3 grid to select cover focus position."""
        from PySide6.QtWidgets import QDialog, QGridLayout, QPushButton, QLabel
        from PySide6.QtCore import QEvent
        
        dialog = QDialog(self)
        dialog.setWindowTitle(t("library.adjust_cover_focus"))
        dialog.setFixedSize(scaled(320, dialog), scaled(380, dialog))
        
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        
        # Instructions
        info = QLabel(t("library.cover_focus_instruction"))
        info.setWordWrap(True)
        info.setObjectName("dialog_intro")
        layout.addWidget(info)
        
        # Load the original image once for all previews
        original_px = None
        if self._img_path:
            try:
                original_px = _load_pixmap_any(self._img_path)
            except Exception:
                pass
        
        # 3x3 grid of buttons showing preview
        grid_layout = QGridLayout()
        grid_layout.setSpacing(8)
        
        focus_positions = [
            "top-left", "top-center", "top-right",
            "center-left", "center", "center-right",
            "bottom-left", "bottom-center", "bottom-right"
        ]
        
        current_focus = getattr(self._entry, 'cover_focus', 'center')
        
        # Use same aspect ratio as actual card (186x240) but half resolution for performance
        card_w, card_h = library_card_size(self)
        preview_w, preview_h = card_w // 2, card_h // 2  # 93x120
        button_w, button_h = scaled(100, self), scaled(125, self)
        
        scaled_px = None
        if original_px and not original_px.isNull():
            scaled_px = scaled_for_screen(
                original_px, preview_w, preview_h,
                Qt.AspectRatioMode.KeepAspectRatioByExpanding)
        
        # Event filter for hover effects
        buttons = []
        
        class HoverFilter(QObject):
            def __init__(self, normal_style, hover_style):
                super().__init__()
                self.normal_style = normal_style
                self.hover_style = hover_style
            
            def eventFilter(self, obj, event):
                if event.type() == QEvent.Type.Enter:
                    obj.setStyleSheet(self.hover_style)
                elif event.type() == QEvent.Type.Leave:
                    obj.setStyleSheet(self.normal_style)
                return super().eventFilter(obj, event)
        
        for i, pos in enumerate(focus_positions):
            btn = QPushButton()
            btn.setFixedSize(button_w, button_h)  # Slightly larger than preview for visible borders
            btn.setCheckable(True)
            btn.setChecked(pos == current_focus)
            
            # Create preview with this focus from the pre-scaled image
            if scaled_px:
                # Calculate crop offset based on focus position (same logic as _make_pixmap)
                extra_w = max(0, scaled_px.width() - preview_w)
                extra_h = max(0, scaled_px.height() - preview_h)
                
                x_off = extra_w // 2
                y_off = extra_h // 2
                
                if "left" in pos:
                    x_off = 0
                elif "right" in pos:
                    x_off = extra_w
                
                if "top" in pos:
                    y_off = 0
                elif "bottom" in pos:
                    y_off = extra_h
                
                preview = scaled_px.copy(x_off, y_off, preview_w, preview_h)
                icon = QIcon(preview)
                btn.setIcon(icon)
                # Add margin so icon doesn't fill entire button - borders will be visible
                btn.setIconSize(preview.size())
            else:
                btn.setText("🖼️")
            
            # Custom hover effect using event filter
            padding = (button_w - preview_w) // 2
            normal_style = (
                f"QPushButton{{background:{palette('bg_elevated')};border:1px solid {palette('border')};border-radius:6px;padding:{padding}px;}}"
                f"QPushButton:checked{{border:2px solid {palette('accent')};}}"
            )
            hover_style = (
                f"QPushButton{{background:{palette('bg_hover')};border:1px solid {palette('accent')};border-radius:6px;padding:{padding}px;}}"
                f"QPushButton:checked{{border:2px solid {palette('accent')};}}"
            )
            btn.setStyleSheet(normal_style)
            
            hover_filter = HoverFilter(normal_style, hover_style)
            btn.installEventFilter(hover_filter)
            
            btn.clicked.connect(lambda checked=False, p=pos: self._set_cover_focus(p, dialog))
            
            buttons.append((btn, hover_filter))
            
            row = i // 3
            col = i % 3
            grid_layout.addWidget(btn, row, col)
        
        layout.addLayout(grid_layout)

        # ── Custom framing ────────────────────────────────────────────────────
        # The grid covers "which ninth"; anything else (pan, zoom, fit mode)
        # lives in the editor below, opened in place on the same dialog.
        custom_btn = QPushButton(t("library.cover_focus_custom"))
        custom_btn.setStyleSheet(
            f"QPushButton{{background:{palette('bg_elevated')};color:{palette('text')};"
            f"border:1px solid {palette('border')};border-radius:6px;padding:7px;font-size:{scaled(12, self)}px;}}"
            f"QPushButton:hover{{border-color:{palette('accent')};}}"
        )
        _current_is_custom = str(current_focus).lower().startswith("custom:")
        if _current_is_custom:
            custom_btn.setText(f"{t('library.cover_focus_custom')} ✓")
        custom_btn.clicked.connect(lambda: self._show_cover_custom_editor(dialog, original_px))
        layout.addWidget(custom_btn)
        layout.addStretch()

        dialog.exec()

    def _show_cover_custom_editor(self, parent_dialog, original_px):
        """Free framing (pan / zoom / fill-fit-stretch) for this cover."""
        from PySide6.QtWidgets import QDialog, QPushButton
        from ui.modal_helpers import information_window_modal
        from ui.widgets.cover_editor import CoverCustomEditor

        if original_px is None or original_px.isNull():
            information_window_modal(
                self, t("library.adjust_cover_focus"), t("library.cover_no_image"))
            return

        dlg = QDialog(self)
        dlg.setWindowTitle(t("library.cover_focus_custom"))
        vbox = QVBoxLayout(dlg)
        vbox.setContentsMargins(16, 16, 16, 16)
        vbox.setSpacing(12)

        editor = CoverCustomEditor(
            original_px, game_name=_clean_tag_display(self._entry.name),
            focus=getattr(self._entry, "cover_focus", "center"), parent=dlg)
        vbox.addWidget(editor)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        cancel_btn = QPushButton(t("common.cancel"))
        cancel_btn.clicked.connect(dlg.reject)
        save_btn = QPushButton(t("common.save_changes"))
        save_btn.setObjectName("primary_btn")
        save_btn.clicked.connect(dlg.accept)
        btn_row.addWidget(cancel_btn)
        btn_row.addWidget(save_btn)
        vbox.addLayout(btn_row)

        if dlg.exec() == QDialog.DialogCode.Accepted:
            # Same commit path as a preset click, so the card refreshes and the
            # preset dialog closes behind it.
            self._set_cover_focus(editor.focus_string(), parent_dialog)

    def _set_cover_focus(self, focus: str, dialog):
        """Set the cover focus and update the entry."""
        self._entry.cover_focus = focus
        lib = get_library()
        lib.update_game(self._entry)
        self._update_cover()
        dialog.accept()

    def set_playing(self, is_playing: bool):
        self._is_playing = bool(is_playing)
        badge = getattr(self, "_playing_badge", None)
        if badge is not None:
            badge.setVisible(is_playing)
        # The status label is the other half of "this game is running", and
        # it used to be left saying whatever the sync state was.
        apply_status = getattr(self, "_apply_status", None)
        if callable(apply_status):
            try:
                apply_status()
            except RuntimeError:
                pass



class GameCard(_GameItemMixin, QFrame, ThemedMixin):
    backup_requested = Signal(str)
    restore_requested= Signal(str)
    remove_requested = Signal(str)
    edit_requested   = Signal(str)
    sync_requested   = Signal(str)
    launch_requested = Signal(str)
    detail_requested = Signal(str)
    review_provisional_requested = Signal(str)
    review_details_requested = Signal(str)       # "values not in sync": pick from another PC's (MainWindow)
    cheats_requested = Signal(str)
    add_to_library_requested = Signal(str)    # a not installed game's card (see set_archived)

    def __init__(self, entry: GameEntry, parent=None):
        super().__init__(parent)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setObjectName("game_card")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._entry = entry
        self._img_path = _find_game_image(entry)
        # Slideshow state
        self._all_images: list[str] = []   # populated lazily on first hover
        self._slideshow_idx: int = 0
        self._slideshow_timer = QTimer(self)
        self._slideshow_timer.setInterval(1800)
        self._slideshow_timer.timeout.connect(self._slideshow_tick)
        # Cover crossfade state — single-label QPainter blend (avoids z-order
        # fights with the badge/dots). Longer + eased so multi-image cards
        # don't feel like a hard cut between slides.
        self._fade_timer = QTimer(self)
        self._fade_timer.setInterval(8)
        self._fade_timer.timeout.connect(self._fade_step)
        self._fade_from: Optional[QPixmap] = None
        self._fade_to: Optional[QPixmap] = None
        self._fade_t: float = 0.0
        # The info box turning through the description and tags while the pointer is on the
        # picture (see ui.widgets.card_details): made the first time a card that has any is hovered.
        self._details = None
        # While the pointer is on the card it is looked at (see _hover_sync): where it is - on the
        # picture or on the info box - decides what the box shows, and that is read from the pointer
        # itself, not only from the enter and leave events the hover effects of the buttons and labels
        # in the box can swallow.
        self._hover_timer = QTimer(self)
        self._hover_timer.setInterval(100)
        self._hover_timer.timeout.connect(self._hover_sync)
        self._build()

    # ── Hover slideshow ───────────────────────────────────────────────────────
    def enterEvent(self, event):
        super().enterEvent(event)
        if getattr(self, '_dragging', False) or bool(_active_drag):
            return
        # Keep the slideshow list in sync with the icon cache on every hover:
        # drop images deleted since the last scan, and force a full re-scan
        # when the cache folder holds images we don't know about yet (a cheap
        # cache-dir listing vs the full exe-folder walk of
        # _find_all_game_images).
        if self._all_images:
            kept = [p for p in self._all_images if Path(p).exists()]
            known = {p.lower() for p in kept}
            if (len(kept) != len(self._all_images)
                    or not _cache_image_files(self._entry).issubset(known)):
                kept = []
            self._all_images = kept
        if not self._all_images:
            self._all_images = _find_all_game_images(self._entry)
            # A re-scan can change the cover too (first image ever added for
            # this game, or the old cover deleted) — reflect it immediately.
            new_cover = self._all_images[0] if self._all_images else None
            if new_cover != self._img_path:
                self._img_path = new_cover
                self._update_cover()
        n = len(self._all_images)
        if n >= 1:
            self._slideshow_idx = 0
            self._dots_bar.setVisible(True)
            self._rebuild_dots(n)
            self._update_dot_highlight()
            if n > 1:
                self._slideshow_timer.start()
        # A look at SaveSync's own working files, now that somebody is about to use a game (at
        # most every ten minutes, however many cards the pointer goes over): see ui.data_guard.
        from ui import data_guard
        data_guard.request("hover", hover=True)
        self._hover_timer.start()
        self._hover_sync()

    def leaveEvent(self, event):
        super().leaveEvent(event)
        self._end_hover()

    def _hover_sync(self):
        """Where the pointer is on the card now, and what that asks for: the name and the version
        move (if they do not fit) anywhere on the card, and the info box turns to the description
        and tags while the pointer is on the picture and back to its buttons while it is on the
        box. Read from the pointer every 100 ms while the card is hovered, so that a transition the
        enter and leave events missed is made at the next look."""
        if not self.isVisible():                # (hidden or gone while hovered: no leave comes)
            self._end_hover()
            return
        pos = self._pointer_pos()
        if not self.rect().contains(pos):
            self._end_hover()
            return
        self._name_lbl.set_hover(True)
        self._version_lbl.set_hover(True)
        if self._entry.description or self._entry.tags:
            ctl = self._details_ctl()
            if self._bottom.geometry().contains(pos):
                ctl.stop()
            else:
                ctl.start()

    def _end_hover(self):
        self._hover_timer.stop()
        self._slideshow_timer.stop()
        self._stop_cover_fade()
        self._dots_bar.setVisible(False)
        if self._details is not None:
            self._details.stop()
        self._name_lbl.set_hover(False)
        self._version_lbl.set_hover(False)
        # Reset to cover image
        self._update_cover()

    def _pointer_pos(self) -> QPoint:
        """The pointer in this card's own coordinates."""
        return self.mapFromGlobal(QCursor.pos())

    def _details_ctl(self):
        if self._details is None:
            from ui.widgets.card_details import CardDetails
            self._details = CardDetails(
                self, self._bottom, self._status_lbl, self._launch_btn,
                [self._status_lbl, self._sync_card_btn, self._play_strip,
                 self._launch_btn, self._backup_btn, self._more_btn],
                lambda: self._entry, self._pointer_pos, lambda: palette("accent"))
        return self._details

    # ── Slideshow dot indicators ──────────────────────────────────────────────
    #
    # Strategy: always show exactly DOTS_VISIBLE dots (7) in a sliding window
    # centred on the active image, iOS-style.  For ≤7 images we show one dot
    # per image exactly.  For >7 images the window scrolls and the two edge
    # dots are rendered at 60 % size to hint that more images exist beyond the
    # visible window.
    #
    _DOTS_VISIBLE = 7   # number of dot slots always shown

    def _rebuild_dots(self, n: int):
        """Create or reuse exactly min(n, _DOTS_VISIBLE) dot widgets."""
        slots = min(n, self._DOTS_VISIBLE)
        _d = scaled(6, self, min_px=5)
        if self._dots_layout.count() != slots:
            while self._dots_layout.count():
                item = self._dots_layout.takeAt(0)
                if item.widget():
                    item.widget().deleteLater()
            for _ in range(slots):
                dot = QWidget()
                dot.setFixedSize(_d, _d)
                r = max(2, _d // 2)
                dot.setStyleSheet(
                    f"background:rgba(255,255,255,0.5);border-radius:{r}px;")
                self._dots_layout.addWidget(dot)
                # Shown NOW: a child added to a visible parent is only shown a
                # turn of the event loop later, and the first hover would draw
                # the bar without its dots.
                dot.show()

        self._total_images = n          # remember total for window calc
        self._dots_slots  = slots

        # The bar is absolutely placed (move), not layout-managed, so it is
        # sized and centred from what it holds — the same way the star rating
        # is placed at once — rather than asked of the layout. adjustSize()
        # measured a bar whose new dots were not shown yet (a layout skips a
        # widget that is not), so the first hover centred a bar with no dots in
        # it and it looked off until the card was rebuilt.
        m = self._dots_layout.contentsMargins()
        bar_w = max(self._dots_bar.minimumWidth(),
                    m.left() + m.right() + slots * _d
                    + max(0, slots - 1) * self._dots_layout.spacing())
        self._dots_bar.setFixedWidth(bar_w)
        cw = getattr(self, "_cw", _CARD_W0)
        x = max(0, (cw - bar_w) // 2)
        dots_y = getattr(self, "_dots_y", scaled(106, self))
        self._dots_bar.move(x, dots_y)

    def _update_dot_highlight(self):
        """Repaint the dot strip for the current _slideshow_idx.

        When total images > _DOTS_VISIBLE the window is centred on the active
        image (clamped to valid range).  Edge dots are shown more dimly when
        there are hidden images beyond them.
        """
        slots = getattr(self, '_dots_slots', 0)
        total = getattr(self, '_total_images', slots)
        if slots == 0:
            return

        idx = self._slideshow_idx

        if total <= slots:
            window_start = 0
        else:
            half = slots // 2
            window_start = max(0, min(idx - half, total - slots))

        for slot in range(slots):
            img_i = window_start + slot
            item = self._dots_layout.itemAt(slot)
            if not item:
                continue
            dot = item.widget()
            if not dot:
                continue

            is_active = (img_i == idx)
            has_more_left  = (slot == 0 and window_start > 0)
            has_more_right = (slot == slots - 1 and window_start + slots < total)
            is_edge_hint   = has_more_left or has_more_right

            if is_active:
                style = f"background:{palette('accent')};border-radius:3px;"
            elif is_edge_hint:
                style = "background:rgba(255,255,255,0.25);border-radius:3px;"
            else:
                style = "background:rgba(255,255,255,0.5);border-radius:3px;"
            dot.setStyleSheet(style)

    def _slideshow_tick(self):
        if getattr(self, '_dragging', False) or bool(_active_drag):
            self._slideshow_timer.stop()
            self._stop_cover_fade()
            self._dots_bar.setVisible(False)
            return
        if not self._all_images:
            self._slideshow_timer.stop()
            return
        # Never start a new slide while the previous crossfade is still
        # painting — interrupting mid-blend was the main source of stutter.
        if self._fade_timer.isActive():
            return
        from_idx = self._slideshow_idx
        self._slideshow_idx = (self._slideshow_idx + 1) % len(self._all_images)
        path = self._all_images[self._slideshow_idx]
        focus = getattr(self._entry, 'cover_focus', 'center')
        px = _make_pixmap(path, getattr(self, "_cw", _CARD_W0),
                          getattr(self, "_ch", _CARD_H0), focus)
        if px and not px.isNull():
            # Blend two freshly rendered cache frames (same path as the
            # clean loop-back to image 0). Using cover.pixmap() as the
            # outgoing frame reused a recomposited blend buffer and made
            # mid-cycle transitions look dirtier than the wrap-around.
            self._start_cover_fade(px, from_path=self._all_images[from_idx])
            self._cover.setText("")
        else:
            # Image was deleted from the cache mid-slideshow — prune every now-
            # missing frame so we stop cycling empties, fall back to the cover,
            # and stop/resync the dot strip (fully re-synced on the next hover).
            self._all_images = [p for p in self._all_images if Path(p).exists()]
            self._stop_cover_fade()
            self._update_cover()
            n = len(self._all_images)
            if n <= 1:
                self._slideshow_timer.stop()
                self._dots_bar.setVisible(False)
            else:
                self._slideshow_idx %= n
                self._rebuild_dots(n)
        self._update_dot_highlight()

    # ── Cover crossfade (eased blend between slideshow frames) ───────────────

    _FADE_MS = 320

    def _norm_fade_frame(self, px: QPixmap) -> QPixmap:
        """Force a slide onto the cover's logical 186×240 at the screen DPR.

        Mismatched sizes / ratios between consecutive cache hits make the
        blend jump even when the opacity ramp itself is smooth.
        Source rect uses px.rect() (device pixels) — the pairing that keeps
        cover framing identical to the static _make_pixmap path.
        """
        dpr = max(1.0, float(display_scale() or 1.0))
        cw = getattr(self, "_cw", _CARD_W0)
        ch = getattr(self, "_ch", _CARD_H0)
        tw = int(round(cw * dpr))
        th = int(round(ch * dpr))
        if (px.width() == tw and px.height() == th
                and abs(float(px.devicePixelRatio() or 1.0) - dpr) < 0.01):
            return px
        out = QPixmap(tw, th)
        out.setDevicePixelRatio(dpr)
        out.fill(Qt.GlobalColor.transparent)
        p = QPainter(out)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        p.drawPixmap(QRectF(0.0, 0.0, float(cw), float(ch)), px, QRectF(px.rect()))
        p.end()
        return out

    def _start_cover_fade(self, new_px: QPixmap, from_path: Optional[str] = None):
        new_px = self._norm_fade_frame(new_px)
        if self._fade_timer.isActive() and self._fade_to is not None \
                and not self._fade_to.isNull():
            # Chain from the intended destination, not a mid-blend frame.
            self._fade_from = QPixmap(self._fade_to)
        else:
            from_px = None
            if from_path:
                focus = getattr(self._entry, 'cover_focus', 'center')
                from_px = _make_pixmap(
                    from_path, getattr(self, "_cw", _CARD_W0),
                    getattr(self, "_ch", _CARD_H0), focus)
            if from_px is None or from_px.isNull():
                cur = self._cover.pixmap()
                if cur is None or cur.isNull():
                    self._cover.setPixmap(new_px)
                    return
                from_px = cur
            self._fade_from = self._norm_fade_frame(QPixmap(from_px))
        self._fade_to = new_px
        self._fade_t = 0.0
        if not self._fade_timer.isActive():
            self._fade_timer.start()

    def _fade_step(self):
        self._fade_t += self._fade_timer.interval() / float(self._FADE_MS)
        if self._fade_t >= 1.0 or self._fade_from is None or self._fade_to is None:
            final = self._fade_to
            self._stop_cover_fade()
            if final is not None and not final.isNull():
                # Settle on the same cache frame the static cover uses, so
                # proportions match image 0 and the next fade starts clean.
                path = (self._all_images[self._slideshow_idx]
                        if self._all_images else None)
                focus = getattr(self._entry, 'cover_focus', 'center')
                settled = _make_pixmap(
                    path, getattr(self, "_cw", _CARD_W0),
                    getattr(self, "_ch", _CARD_H0), focus) if path else None
                self._cover.setPixmap(
                    settled if settled and not settled.isNull() else final)
            return
        # Smoothstep easing — linear opacity looked snappy at the ends.
        t = self._fade_t
        t = t * t * (3.0 - 2.0 * t)
        dpr = max(1.0, float(self._fade_to.devicePixelRatio() or 1.0))
        blended = QPixmap(self._fade_to.size())
        blended.setDevicePixelRatio(dpr)
        # Opaque cover chrome under both frames. Keeping the outgoing slide
        # fully opaque under the incoming one made letterboxed / custom-focus
        # slides (fit bars, transparent margins) show a ghost of image 1
        # after image 2 was already up — then the settle step cleared it.
        # The wrap-around to image 0 hid the bug when that frame was full-bleed.
        # True crossfade on a solid backdrop: no ghost, no chrome flash.
        blended.fill(QColor(palette("bg_elevated")))
        target = QRectF(0.0, 0.0,
                        blended.width() / dpr, blended.height() / dpr)
        p = QPainter(blended)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        p.setOpacity(1.0 - t)
        p.drawPixmap(target, self._fade_from, QRectF(self._fade_from.rect()))
        p.setOpacity(t)
        p.drawPixmap(target, self._fade_to, QRectF(self._fade_to.rect()))
        p.end()
        self._cover.setPixmap(blended)

    def _stop_cover_fade(self):
        if self._fade_timer.isActive():
            self._fade_timer.stop()
        self._fade_from = None
        self._fade_to = None
        self._fade_t = 0.0

    def _build(self):
        self._cw, self._ch = library_card_size(self)
        cw, ch = self._cw, self._ch
        self.setFixedSize(cw, ch)
        # Frame: QSS when the card has no folder colour, inline when it does.
        # NOT registered with _sty — refresh_styles() calls this directly, so
        # the objectName and the sheet always move together.
        self._apply_card_style()

        # ── Cover fills the entire card ───────────────────────────────────────
        # The card's children are styled from the theme QSS by objectName
        # rather than each getting its own stylesheet: a library page holds
        # one of each per card, and a widget carrying its own sheet costs
        # about 3x more to re-polish when the theme changes.
        self._cover = QLabel(self)
        self._cover.setObjectName("game_card_cover")
        self._cover.setFixedSize(cw, ch)
        self._cover.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._update_cover()

        # Playing badge (top-left overlay)
        self._playing_badge = QLabel(f"▶ {t('library.playing').upper()}", self)
        self._playing_badge.setObjectName("playing_badge")
        self._playing_badge.setVisible(False)
        self._playing_badge.move(scaled(8, self), scaled(8, self))
        self._playing_badge.adjustSize()

        # Slideshow dot indicators (bottom-center, visible only on hover)
        self._dots_bar = QWidget(self)
        self._dots_bar.setObjectName("game_card_dots")
        self._dots_layout = QHBoxLayout(self._dots_bar)
        self._dots_layout.setContentsMargins(
            scaled(12, self), scaled(6, self), scaled(12, self), scaled(6, self))
        self._dots_layout.setSpacing(scaled(5, self))
        self._dots_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._dots_slots = 0
        self._total_images = 0
        self._dots_bar.setFixedHeight(scaled(20, self))
        self._dots_bar.setMinimumWidth(scaled(40, self))
        self._dots_bar.setVisible(False)
        bottom_y = int(round(ch * 130 / 240))
        bottom_h = max(scaled(90, self), ch - bottom_y)
        self._dots_y = max(scaled(8, self), bottom_y - scaled(26, self))
        self._dots_bar.move(0, self._dots_y)
        self._dots_bar.adjustSize()

        # ── Bottom info overlay (absolute positioned, full width) ─────────────
        # Translucent tint over the cover; the per-theme rgba lives in the QSS.
        self._bottom = QWidget(self)
        self._bottom.setObjectName("game_card_bottom")
        self._bottom.setGeometry(0, bottom_y, cw, bottom_h)
        bl = QVBoxLayout(self._bottom)
        bl.setContentsMargins(
            scaled(10, self), scaled(6, self), scaled(10, self), scaled(6, self))
        bl.setSpacing(2)

        # The name, and to its right the version of the exe the game runs from - the same readout
        # as in Add/Edit (see _apply_title).
        self._name_lbl = MarqueeLabel(pad=0, flexible=True)
        self._name_lbl.setObjectName("game_card_name")
        self._version_lbl = MarqueeLabel(pad=scaled(4, self))
        self._version_lbl.setObjectName("game_card_version")
        self._version_lbl.setToolTip(t("add_game.exe_version_tooltip"))
        self._version_lbl.setVisible(False)
        self._apply_title()

        # Sync-status label with a hover effect: shows when the game was last
        # synced while hovered (no popup — in-place text swap). Its palette-
        # derived text/style is (re)computed by _apply_status from _entry.
        self._status_lbl = _HoverSwapLabel()
        self._apply_status()

        _title_row = QHBoxLayout()
        _title_row.setContentsMargins(0, 0, 0, 0)
        _title_row.setSpacing(scaled(6, self))
        _title_row.addWidget(self._name_lbl, 1)
        _title_row.addWidget(self._version_lbl, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        bl.addLayout(_title_row)

        # Status row: status label + compact sync button side-by-side
        _status_row = QHBoxLayout()
        _status_row.setContentsMargins(0, 0, 0, 0)
        _status_row.setSpacing(4)
        _status_row.addWidget(self._status_lbl, 1)
        self._sync_card_btn = QPushButton(t("buttons.sync"))
        # card_flat_btn, not the shared icon_btn: no background of its own,
        # because the bottom overlay propagates its rgba fill to children and
        # painted this button as a darker rectangle.
        self._sync_card_btn.setObjectName("card_flat_btn")
        _sw, _sh = scaled(22, self), scaled(18, self)
        self._sync_card_btn.setFixedSize(_sw, _sh)
        lock_min_size(self._sync_card_btn, _sw, _sh,
                      policy_h=QSizePolicy.Policy.Fixed,
                      policy_v=QSizePolicy.Policy.Fixed)
        self._sync_card_btn.setToolTip(t("sync.sync_now"))
        self._sync_card_btn.clicked.connect(lambda: self.sync_requested.emit(self._entry.id))
        _status_row.addWidget(self._sync_card_btn)
        bl.addLayout(_status_row)

        # Playtime left, rating on the right edge (see _PlayRatingStrip).
        self._play_strip = _PlayRatingStrip(self._entry)
        self._playtime_lbl = self._play_strip.playtime_lbl
        self._rating = self._play_strip.rating
        bl.addWidget(self._play_strip)

        # Action bar
        bar = QHBoxLayout()
        bar.setContentsMargins(0, scaled(4, self), 0, 0)
        bar.setSpacing(scaled(4, self))

        self._launch_btn = QPushButton(t("buttons.play"))
        # card_play_btn: the shared primary_btn look, tightened for the card.
        self._launch_btn.setObjectName("card_play_btn")
        self._launch_btn.setFixedHeight(scaled(26, self))
        lock_min_size(self._launch_btn, h=scaled(26, self),
                      policy_v=QSizePolicy.Policy.Fixed)
        self._launch_btn.clicked.connect(lambda: self.launch_requested.emit(self._entry.id))

        self._backup_btn = QPushButton(t("buttons.backup"))
        # Same transparency treatment as the ⟳ sync button above, one size up.
        self._backup_btn.setObjectName("card_flat_btn_lg")
        _bw = scaled(26, self)
        self._backup_btn.setFixedSize(_bw, _bw)
        lock_min_size(self._backup_btn, _bw, _bw,
                      policy_h=QSizePolicy.Policy.Fixed,
                      policy_v=QSizePolicy.Policy.Fixed)
        self._backup_btn.setToolTip(t("library.backup_now"))
        self._backup_btn.clicked.connect(lambda: self.backup_requested.emit(self._entry.id))

        more_btn = QPushButton(t("buttons.more"))
        # card_more_btn, not the shared icon_btn: it keeps a solid backdrop so
        # the small ⋯ glyph stays readable over the cover art (see the QSS).
        more_btn.setObjectName("card_more_btn")
        more_btn.setFixedSize(_bw, _bw)
        lock_min_size(more_btn, _bw, _bw,
                      policy_h=QSizePolicy.Policy.Fixed,
                      policy_v=QSizePolicy.Policy.Fixed)
        more_btn.clicked.connect(lambda: self._show_context_menu(more_btn))
        self._more_btn = more_btn

        bar.addWidget(self._launch_btn, 1)
        bar.addWidget(self._backup_btn)
        bar.addWidget(more_btn)
        bl.addLayout(bar)

    def _card_style(self) -> str:
        """Inline frame style — ONLY for a card filed under a coloured folder.

        The colour is per-card state, so that variant can't live in the
        theme QSS. Without a folder the card takes #game_card_grid instead
        and carries no stylesheet at all, which is the common case and the
        one worth keeping cheap on a theme switch.
        """
        folder_color = self._get_folder_color()
        if not folder_color:
            return ""
        return f"""
            QFrame#game_card {{
                background: {palette('bg_card')};
                border: 1px solid {palette('border')};
                border-left: 3px solid {folder_color};
                border-radius: 10px;
            }}
            QFrame#game_card:hover {{
                border-color: {palette('border_hover')};
                border-left: 3px solid {folder_color};
                background: {palette('bg_hover')};
            }}
        """

    def _apply_card_style(self):
        """Swap between the QSS-styled frame and the folder-colour variant.

        The objectName has to move too: the inline rules are written for
        #game_card, and leaving the name at #game_card_grid would let the
        plain QSS rule paint over the folder border.
        """
        sheet = self._card_style()
        self.setObjectName("game_card" if sheet else "game_card_grid")
        self.setStyleSheet(sheet)
        self.style().unpolish(self)
        self.style().polish(self)

    def _apply_title(self):
        """The name, with the version of the exe the game runs from to its right: what Add/Edit
        shows beside Engine - the version token alone ("v1.2.3"), and nothing when the folders name
        none. The name takes the room the version leaves; a version too long for its share moves
        back and forth while the card is hovered (see MarqueeLabel)."""
        from core.library import game_version
        # _clean_tag_display heals a name still stored with HTML entities
        # ("N&amp;R") for display, without rewriting the stored value.
        disp = _clean_tag_display(self._entry.name)
        if getattr(self, "_archived", False):
            version = getattr(self, "_archived_version", "")     # (see set_archived)
        else:
            version = game_version(self._entry)                   # (the one typed by hand first)
        row_w = max(40, getattr(self, "_cw", _CARD_W0) - scaled(20, self))     # (the box's margins)
        self._version_lbl.fit(version, int(row_w * 0.42))
        # (the name takes what the version leaves; too long, it ends in "..." and moves on hover)
        self._name_lbl.setText(disp)
        self._name_lbl.setToolTip(disp)

    def set_archived(self, version: str = "") -> None:
        """A game that is not installed (the Library's Not installed view, core.archive_games): the same card -
        cover, title and version, playtime, rating - with "Add to library" where Play is, and none of what only
        a library game has: no backup, no sync. The ⋯ menu edits its card, adds it, or deletes its archive.
        *version*: read off the archive (core.archive_games.version_for) - its program is usually not on this
        disk any more, so the card cannot find it the way a library card does."""
        self._archived = True
        self._archived_version = version or ""
        self._launch_btn.setText(t("overlay.add_to_library"))
        self._launch_btn.clicked.disconnect()
        self._launch_btn.clicked.connect(lambda: self.add_to_library_requested.emit(self._entry.id))
        for w in (self._backup_btn, self._sync_card_btn):
            w.setVisible(False)
        self._apply_title()
        self._apply_status()

    def _apply_status(self):
        """(Re)compute the sync-status label's text + palette-derived styles
        from the current entry. Used at build, on refresh(entry) and on a
        theme switch so the badge colour always matches state AND theme."""
        if getattr(self, "_archived", False):
            text = f"📦  {t('library.status_not_installed')}"
            style = f"color:{palette('text_muted')};font-size:{scaled(10, self)}px;font-weight:500;background:transparent;"
            self._status_lbl.set_texts(text, style, text, style)
            return
        status = _display_sync_status(
            self._entry, playing=bool(getattr(self, "_is_playing", False)))
        # The scaled size, not a literal one. The NORMAL text below
        # already uses scaled(10) — but this style is set inline on
        # the widget, and inline sheets never pass through
        # scale_stylesheet_fonts, which only rewrites the theme QSS
        # at apply time. So the hover text stayed at its design size
        # inside a row that had grown around it, and read as tiny
        # next to the label it replaces.
        _st_hover, _st_hover_style = _sync_hover(
            self._entry, f"{scaled(10, self)}px")
        self._status_lbl.set_texts(
            f"{STATUS_ICONS.get(status,'?')}  {t(f'library.status_{status}')}",
            f"color:{_status_color(status)};font-size:{scaled(10, self)}px;font-weight:500;background:transparent;",
            _st_hover, _st_hover_style,
        )

    def refresh_styles(self):
        # Everything on the card is styled by objectName and was already
        # re-resolved by the stylesheet swap. Only the frame (when the card
        # carries a folder colour) and the state-dependent status badge are
        # recomputed. NO card is recreated.
        super().refresh_styles()
        self._apply_card_style()
        self._apply_status()
        self._playtime_lbl.refresh_styles()
        self._rating.refresh_styles()

    def _get_folder_color(self) -> str:
        cat = self._entry.category
        if not cat:
            return ""
        folders = get_config().get("library_folders", [])
        _ensure_children_field(folders)
        color_key = _get_folder_color_by_path(folders, cat)
        return palette(color_key) if color_key else ""

    def _update_cover(self):
        focus = getattr(self._entry, 'cover_focus', 'center')
        px = _make_pixmap(
            self._img_path, getattr(self, "_cw", _CARD_W0),
            getattr(self, "_ch", _CARD_H0), focus)
        if px:
            self._cover.setPixmap(px)
            self._cover.setText("")
        else:
            _show_placeholder(self._cover, self._entry, scaled(56, self))

    def refresh(self, entry: GameEntry):
        self._entry = entry
        if self._details is not None:
            self._details.stop()        # (the box goes back to what it was; the next hover reads the new entry)
        # Invalidate the cached slideshow list so images added or deleted since
        # the last scan (e.g. after editing details, or clearing the icon cache)
        # are re-picked-up on the next hover instead of cycling stale frames.
        self._all_images = []
        new_img = _find_game_image(entry)
        # No cover: the placeholder is the program's icon, so it follows the
        # exe path too, not only a change of image.
        if new_img != self._img_path or new_img is None:
            self._img_path = new_img
            self._update_cover()
        self._apply_title()
        self._apply_status()   # self._entry already == entry (set above)
        self._playtime_lbl.set_entry(entry)
        self._play_strip.set_rating(entry.average_rating())
        self._apply_card_style()

    def update_locale(self):
        self._launch_btn.setText(t("overlay.add_to_library") if getattr(self, "_archived", False)
                                 else t("buttons.play"))
        self._backup_btn.setToolTip(t("library.backup_now"))
        self._sync_card_btn.setToolTip(t("sync.sync_now"))
        self._playing_badge.setText(f"▶ {t('library.playing').upper()}")
        self._playing_badge.adjustSize()
        self.refresh(self._entry)


# ── Game Row (list view) ──────────────────────────────────────────────────────

class GameRow(_GameItemMixin, QFrame, ThemedMixin):
    backup_requested = Signal(str)
    restore_requested= Signal(str)
    remove_requested = Signal(str)
    edit_requested   = Signal(str)
    sync_requested   = Signal(str)
    launch_requested = Signal(str)
    detail_requested = Signal(str)
    review_provisional_requested = Signal(str)
    review_details_requested = Signal(str)       # "values not in sync": pick from another PC's (MainWindow)
    cheats_requested = Signal(str)
    add_to_library_requested = Signal(str)    # a not installed game's row (see set_archived)

    def __init__(self, entry: GameEntry, parent=None):
        super().__init__(parent)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setObjectName("game_card")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._entry = entry
        self._img_path = _find_game_image(entry)
        self._build()

    def _build(self):
        row = QHBoxLayout(self)
        row.setContentsMargins(12, 10, 12, 10)
        row.setSpacing(12)

        # Thumbnail
        # Styled from the theme QSS by objectName, like the card's children —
        # see the note in GameCard._build.
        self._thumb = QLabel()
        self._thumb.setObjectName("game_row_thumb")
        _th = scaled(48, self)
        self._thumb.setFixedSize(_th, _th)
        self._thumb.setAlignment(Qt.AlignmentFlag.AlignCenter)
        focus = getattr(self._entry, 'cover_focus', 'center')
        px = _make_pixmap(self._img_path, _th, _th, focus)
        if px:
            self._thumb.setPixmap(px)
        else:
            _show_placeholder(self._thumb, self._entry, scaled(32, self))
        row.addWidget(self._thumb)

        # Folder color dot
        self._folder_dot = QLabel("●")
        self._folder_dot.setFixedWidth(scaled(14, self))
        self._folder_dot.setAlignment(Qt.AlignmentFlag.AlignCenter)
        # (its room is kept when a game has no folder: every row's title starts at the same x)
        _dot_sp = self._folder_dot.sizePolicy()
        _dot_sp.setRetainSizeWhenHidden(True)
        self._folder_dot.setSizePolicy(_dot_sp)
        self._update_folder_dot()
        row.addWidget(self._folder_dot)

        # Info
        info = QVBoxLayout()
        info.setSpacing(3)
        # Name + rating on one line: the score belongs to the title, not to
        # the playtime/meta row underneath. The name and, right beside it, the
        # version of the exe the game runs from (what the card shows) sit in a
        # title zone as wide in every row (_fit_title_zone), and the stars come
        # after it - one column, row under row, however long each name is: a
        # name too long for the zone is cut and moves while the row is hovered,
        # it no longer pushes its stars out of line.
        name_row = QHBoxLayout()
        name_row.setSpacing(8)
        name_row.setContentsMargins(0, 0, 0, 0)
        self._title_zone = QWidget()
        self._title_zone.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        zone = QHBoxLayout(self._title_zone)
        zone.setContentsMargins(0, 0, 0, 0)
        zone.setSpacing(scaled(6, self))
        self._name_lbl = MarqueeLabel(pad=0, flexible=True)
        self._name_lbl.setObjectName("game_name")
        self._name_lbl.setText(_clean_tag_display(self._entry.name))
        self._name_lbl.setToolTip(_clean_tag_display(self._entry.name))
        self._version_lbl = MarqueeLabel(pad=scaled(4, self))
        self._version_lbl.setObjectName("game_row_version")
        self._version_lbl.setToolTip(t("add_game.exe_version_tooltip"))
        self._version_lbl.setVisible(False)
        zone.addWidget(self._name_lbl, 0)
        zone.addWidget(self._version_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        zone.addStretch(1)
        # A bare QLabel compresses to a sliver at narrow widths, so list rows
        # became a wall of buttons with the title gone — the "list view cut
        # off" report. Keep a readable floor: the page then H-scrolls instead
        # of crushing the row.
        self._title_zone.setMinimumWidth(scaled(220, self, min_px=180))
        self._title_zone.setFixedHeight(max(self._name_lbl.sizeHint().height(), scaled(18, self)))
        name_row.addWidget(self._title_zone, 0)
        self._rating = StarRating(self._entry.average_rating(),
                                  star_size=10, font_size=11)
        self._rating.setFixedWidth(self._rating.column_width())     # (any score: the next column stays put too)
        name_row.addWidget(self._rating, 0)
        name_row.addStretch(1)
        self._row_version = ""
        self._status_col_w = 0
        from core.library import game_version
        self._apply_version(game_version(self._entry))

        meta = QHBoxLayout()
        meta.setSpacing(12)
        self._played_lbl = QLabel(f"{t('library.last_played')}: {_fmt_dt(self._entry.last_played)}")
        self._played_lbl.setObjectName("game_meta")
        self._synced_lbl = QLabel(f"{t('library.last_synced')}: {_fmt_dt(self._entry.last_synced)}")
        self._synced_lbl.setObjectName("game_meta")
        # Playtime with a hover effect: total normally, most recent session's
        # duration while hovered (in-place text swap, no popup). Palette-derived
        # styles are (re)computed by _apply_playtime from _entry.
        self._playtime_lbl = _HoverSwapLabel(hold_width=True)    # (its hover never pushes the row's buttons)
        self._playtime_lbl.setObjectName("game_meta")
        self._apply_playtime()
        meta.addWidget(self._played_lbl)
        meta.addWidget(self._synced_lbl)
        meta.addWidget(self._playtime_lbl)
        meta.addStretch()

        info.addLayout(name_row)
        info.addLayout(meta)
        row.addLayout(info, 1)

        # Playing badge
        self._playing_badge = QLabel(f"▶ {t('library.playing').upper()}")
        self._playing_badge.setObjectName("playing_badge")   # shared with the card view
        self._playing_badge.setVisible(False)
        row.addWidget(self._playing_badge)

        # Status (text + palette-derived colour recomputed by _apply_status)
        self._status_lbl = QLabel()
        self._status_lbl.setObjectName("_status")
        self._apply_status()
        row.addWidget(self._status_lbl)

        # Buttons — compact icon row: [▶ play] [💾 backup] [⟳ sync] [⋯ more].
        # The play button is an ICON like its neighbours (the wide "▶ Play"
        # text button belongs to the card view only).
        self._launch_btn = QPushButton("▶")
        # row_play_btn, not the shared primary_btn: the zero padding this
        # needs (and the cancelled :pressed) live with the rule in the theme.
        self._launch_btn.setObjectName("row_play_btn")
        _rw = scaled(28, self)
        self._launch_btn.setFixedSize(_rw, _rw)
        lock_min_size(self._launch_btn, _rw, _rw,
                      policy_h=QSizePolicy.Policy.Fixed,
                      policy_v=QSizePolicy.Policy.Fixed)
        self._launch_btn.setToolTip(t("buttons.play").lstrip("▶").strip())
        self._launch_btn.clicked.connect(lambda: self.launch_requested.emit(self._entry.id))

        self._backup_btn = QPushButton(t("buttons.backup"))
        self._backup_btn.setObjectName("icon_btn")
        self._backup_btn.setFixedSize(_rw, _rw)
        lock_min_size(self._backup_btn, _rw, _rw,
                      policy_h=QSizePolicy.Policy.Fixed,
                      policy_v=QSizePolicy.Policy.Fixed)
        self._backup_btn.setToolTip(t("library.backup_now"))
        self._backup_btn.clicked.connect(lambda: self.backup_requested.emit(self._entry.id))

        self._sync_btn = QPushButton(t("buttons.sync"))
        self._sync_btn.setObjectName("icon_btn")
        self._sync_btn.setFixedSize(_rw, _rw)
        lock_min_size(self._sync_btn, _rw, _rw,
                      policy_h=QSizePolicy.Policy.Fixed,
                      policy_v=QSizePolicy.Policy.Fixed)
        self._sync_btn.setToolTip(t("sync.sync_now"))
        self._sync_btn.clicked.connect(lambda: self.sync_requested.emit(self._entry.id))

        more_btn = QPushButton(t("buttons.more"))
        more_btn.setObjectName("icon_btn")
        more_btn.setFixedSize(_rw, _rw)
        lock_min_size(more_btn, _rw, _rw,
                      policy_h=QSizePolicy.Policy.Fixed,
                      policy_v=QSizePolicy.Policy.Fixed)
        more_btn.clicked.connect(lambda: self._show_context_menu(more_btn))
        self._more_btn = more_btn

        for b in (self._launch_btn, self._backup_btn, self._sync_btn, more_btn):
            row.addWidget(b)

    def set_archived(self, version: str = "") -> None:
        """A game that is not installed (see GameCard.set_archived): the same row - title, rating, playtime,
        last played - with an "Add to library" button where the play icon is, and no backup, sync or last
        synced. The ⋯ menu edits its card, adds it, or deletes its archive. *version*: beside the name, as on a
        library row."""
        self._archived = True
        self._archived_version = version or ""
        btn = self._launch_btn
        btn.clicked.disconnect()
        btn.clicked.connect(lambda: self.add_to_library_requested.emit(self._entry.id))
        btn.setObjectName("primary_btn")        # a text button now, not the round play icon
        btn.setText(t("overlay.add_to_library"))
        btn.setToolTip("")
        _rh = btn.height() or scaled(28, self)
        btn.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        btn.setMinimumSize(0, _rh)
        btn.setMaximumSize(16777215, _rh)
        btn.style().unpolish(btn)
        btn.style().polish(btn)
        for w in (self._backup_btn, self._sync_btn, self._synced_lbl):
            w.setVisible(False)
        self._apply_status()
        self._apply_version(self._archived_version)

    def enterEvent(self, event):
        super().enterEvent(event)
        self._name_lbl.set_hover(True)          # (moves only if it does not fit)
        self._version_lbl.set_hover(True)

    def leaveEvent(self, event):
        super().leaveEvent(event)
        self._name_lbl.set_hover(False)
        self._version_lbl.set_hover(False)

    # ── the title zone: name + version, as wide in every row ─────────────────

    def _apply_version(self, version: str) -> None:
        """Show *version* beside the name (nothing when there is none) and lay the title zone out again."""
        self._row_version = version or ""
        zone_w = self._title_zone.width() if self._title_zone.width() > 0 else scaled(300, self)
        self._version_lbl.fit(self._row_version, int(zone_w * 0.42))
        self._fit_title_zone()

    def _status_column_width(self) -> int:
        """The widest the status label can be in this language (its min-width otherwise): the room kept for
        it is the same in every row, whatever each row's own status says."""
        if not self._status_col_w:
            from PySide6.QtGui import QFont, QFontMetrics
            font = QFont(self._status_lbl.font())
            font.setPixelSize(scaled(11, self))
            font.setWeight(QFont.Weight.DemiBold)
            fm = QFontMetrics(font)
            texts = [f"{icon} {t(f'library.status_{k}')}" for k, icon in STATUS_ICONS.items()]
            texts.append(f"📦 {t('library.status_not_installed')}")
            self._status_col_w = max([90] + [fm.horizontalAdvance(x) for x in texts]) + 4
        return self._status_col_w

    def _fit_title_zone(self) -> None:
        """The title zone's width, worked out from the row's width and the room the rest of a row can take -
        the same sum in every row of the list (the widest status in this language, the "playing" badge as if
        shown), so the stars after it line up row under row. Never narrower than its floor (the page then
        scrolls sideways) nor wider than about half the row (the stars stay near the names)."""
        lay = self.layout()
        w = self.width()
        if lay is None or w <= 0 or not hasattr(self, "_more_btn"):
            return
        sp = lay.spacing()
        m = lay.contentsMargins()
        # (contentsRect: inside the frame's own style-sheet padding and border, which the layout's margins leave out)
        inner = self.contentsRect().width() - m.left() - m.right()
        left = self._thumb.width() + sp + self._folder_dot.width() + sp
        right = self._status_column_width() + sp
        # (room kept for the game being played; measured with its style sheet on - a widget never shown is not
        # polished yet, and without its padding and font it measured narrower than it shows)
        self._playing_badge.ensurePolished()
        right += self._playing_badge.sizeHint().width() + sp
        for b in (self._launch_btn, self._backup_btn, self._sync_btn, self._more_btn):
            if not b.isHidden():
                b.ensurePolished()
                right += max(b.width(), b.sizeHint().width()) + sp
        avail = inner - left - right - self._rating.width() - 8 - 6     # (the name row's spacing, and some slack)
        floor = scaled(220, self, min_px=180)
        zone_w = max(floor, min(avail, int(w * 0.55)))
        if self._title_zone.width() != zone_w or self._title_zone.minimumWidth() != zone_w:
            self._title_zone.setFixedWidth(zone_w)
        if self._row_version:
            self._version_lbl.fit(self._row_version, int(zone_w * 0.42))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if event.size().width() != event.oldSize().width():
            self._fit_title_zone()

    def _update_folder_dot(self):
        cat = self._entry.category
        if not cat:
            self._folder_dot.setVisible(False)
            return
        folders = get_config().get("library_folders", [])
        _ensure_children_field(folders)
        color_key = _get_folder_color_by_path(folders, cat)
        if color_key:
            style = f"color:{palette(color_key)};font-size:{scaled(14, self)}px;background:transparent;"
            self._folder_dot.setStyleSheet(style)
            self._folder_dot.setVisible(True)
        else:
            self._folder_dot.setVisible(False)

    def _apply_status(self):
        """(Re)compute the status label's text + palette-derived colour from
        the current entry (state + theme dependent)."""
        if getattr(self, "_archived", False):
            self._status_lbl.setText(f"📦 {t('library.status_not_installed')}")
            self._status_lbl.setStyleSheet(
                f"color:{palette('text_muted')};font-size:{scaled(11, self)}px;font-weight:600;"
                "min-width:90px;background:transparent;")
            return
        status = _display_sync_status(
            self._entry, playing=bool(getattr(self, "_is_playing", False)))
        self._status_lbl.setText(f"{STATUS_ICONS.get(status,'?')} {t(f'library.status_{status}')}")
        style = f"color:{_status_color(status)};font-size:{scaled(11, self)}px;font-weight:600;min-width:90px;background:transparent;"
        self._status_lbl.setStyleSheet(style)

    def _apply_playtime(self):
        """(Re)compute the hover-swap playtime label from the current entry."""
        pt = self._entry.get_playtime_formatted()
        # Scaled, for the same reason as the sync hover above.
        _pt_hover, _pt_hover_style = _session_hover(
            self._entry, f"{scaled(11, self)}px")
        self._playtime_lbl.set_texts(
            f"🕐 {pt}" if self._entry.playtime_seconds > 0 else "",
            f"color:{palette('text_muted')};font-size:{scaled(11, self)}px;",
            _pt_hover, _pt_hover_style,
            # (when the row has no room for "Last session: …", the session alone)
            hover_short=(f"▶ {self._entry.get_last_session_formatted()}" if _pt_hover else ""),
        )

    def refresh(self, entry: GameEntry):
        self._entry = entry
        new_img = _find_game_image(entry)
        if new_img != self._img_path or new_img is None:
            self._img_path = new_img
            focus = getattr(entry, 'cover_focus', 'center')
            px = _make_pixmap(new_img, 48, 48, focus)
            if px:
                self._thumb.setPixmap(px)
            else:
                _show_placeholder(self._thumb, entry, scaled(32, self))
        self._name_lbl.setText(_clean_tag_display(entry.name))
        self._name_lbl.setToolTip(_clean_tag_display(entry.name))
        self._played_lbl.setText(f"{t('library.last_played')}: {_fmt_dt(entry.last_played)}")
        self._synced_lbl.setText(f"{t('library.last_synced')}: {_fmt_dt(entry.last_synced)}")
        self._apply_playtime()   # self._entry already == entry (set above)
        self._rating.set_value(entry.average_rating())
        self._apply_status()
        self._update_folder_dot()
        from core.library import game_version
        self._apply_version(getattr(self, "_archived_version", "") if getattr(self, "_archived", False)
                            else game_version(entry))

    def refresh_styles(self):
        # Thumb, playing badge, play button, name and meta labels are all
        # styled by the global QSS via their objectName and follow the app
        # stylesheet on their own. Only the state-dependent ones are
        # recomputed here:
        super().refresh_styles()
        self._apply_status()
        self._apply_playtime()
        self._rating.refresh_styles()
        self._update_folder_dot()

    def update_locale(self):
        self._status_col_w = 0
        self._version_lbl.setToolTip(t("add_game.exe_version_tooltip"))
        if getattr(self, "_archived", False):
            self._launch_btn.setText(t("overlay.add_to_library"))
            self.refresh(self._entry)
            return
        # Icon button: the glyph is locale-independent, only the tooltip moves.
        self._launch_btn.setToolTip(t("buttons.play").lstrip("▶").strip())
        self._backup_btn.setToolTip(t("library.backup_now"))
        self._sync_btn.setToolTip(t("sync.sync_now"))
        self._playing_badge.setText(f"▶ {t('library.playing').upper()}")
        self.refresh(self._entry)


# ── LibraryPage ───────────────────────────────────────────────────────────────

