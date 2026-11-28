"""
SaveSync - Game Library
Manages the list of tracked games with their save paths.
"""
import copy
import json
import logging
import threading
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QObject, Signal, QTimer

from core.constants import LIBRARY_FILE

logger = logging.getLogger(__name__)


def tag_merge_key(tag: str) -> str:
    """Canonical merge key for a tag: case-insensitive AND separator-
    insensitive. "2D Game", "2d-game" and "2d_game" all collapse to
    "2d game" — the single key every tag-merging/dedup path (library
    self-heal, filter panel, add/edit dialog) must agree on, so no pair
    of separator variants can ever branch into two catalog entries."""
    import re
    return re.sub(r"[\s_\-]+", " ", (tag or "").casefold()).strip()


# ── Languages ────────────────────────────────────────────────────────────────
# What a source says a game supports comes in every spelling there is: DLsite's
# icon codes ("JPN", "CHI_HANS"), VNDB's tags ("ja", "zh-Hans"), Steam's names
# ("Simplified Chinese", "Spanish - Spain"), and the Japanese names DLsite uses
# on a page it did not localize. They are stored once, as English names.
_LANGUAGE_ALIASES: dict[str, str] = {}
for _name, _aliases in {
    "English": ("en", "eng", "en-us", "en-gb", "english", "英語", "英語版"),
    "Japanese": ("ja", "jp", "jpn", "ja-jp", "japanese", "日本語"),
    "Chinese (Simplified)": ("zh-hans", "zh_hans", "zh-cn", "zh-sg", "chi_hans", "zho-hans",
                             "simplified chinese", "chinese (simplified)", "chinese simplified",
                             "簡体中文", "简体中文", "簡体字", "简体"),
    "Chinese (Traditional)": ("zh-hant", "zh_hant", "zh-tw", "zh-hk", "chi_hant", "zho-hant",
                              "traditional chinese", "chinese (traditional)", "chinese traditional",
                              "繁体中文", "繁體中文", "繁体字", "繁體"),
    "Chinese": ("zh", "chi", "zho", "chinese", "中文", "中国語"),
    "Korean": ("ko", "ko_kr", "ko-kr", "kor", "korean", "한국어", "韓国語", "韓国語版"),
    "Spanish": ("es", "spa", "spanish", "español", "スペイン語"),
    "German": ("de", "ger", "deu", "german", "deutsch", "ドイツ語"),
    "French": ("fr", "fre", "fra", "french", "français", "フランス語"),
    "Italian": ("it", "ita", "italian", "italiano", "イタリア語"),
    "Portuguese": ("pt", "por", "pt-br", "pt-pt", "portuguese", "português", "ポルトガル語"),
    "Russian": ("ru", "rus", "russian", "русский", "ロシア語"),
    "Indonesian": ("id", "ind", "indonesian", "インドネシア語"),
    "Thai": ("th", "tha", "thai", "タイ語"),
    "Vietnamese": ("vi", "vie", "vietnamese", "ベトナム語"),
    "Turkish": ("tr", "tur", "turkish", "トルコ語"),
    "Polish": ("pl", "pol", "polish"),
    "Ukrainian": ("uk", "ukr", "ukrainian"),
    "Arabic": ("ar", "ara", "arabic"),
    "Dutch": ("nl", "nld", "dut", "dutch"),
    "Swedish": ("sv", "swe", "swedish"),
    "Czech": ("cs", "cze", "ces", "czech"),
    "Hungarian": ("hu", "hun", "hungarian"),
    "Romanian": ("ro", "rum", "ron", "romanian"),
    "Greek": ("el", "gre", "ell", "greek"),
    "Hebrew": ("he", "heb", "hebrew"),
    "Finnish": ("fi", "fin", "finnish"),
    "Danish": ("da", "dan", "danish"),
    "Norwegian": ("no", "nb", "nor", "norwegian"),
    "Hindi": ("hi", "hin", "hindi"),
    "Bulgarian": ("bg", "bul", "bulgarian"),
    "Filipino": ("fil", "tl", "filipino"),
    "Malay": ("ms", "may", "msa", "malay"),
}.items():
    for _a in _aliases:
        _LANGUAGE_ALIASES[_a] = _name
# "This game has no text to translate" is not a language.
_LANGUAGE_NONE = frozenset({
    "", "nm", "nol", "none", "n/a", "no language", "language not required",
    "language independent", "alingual", "言語不要", "言語なし",
})


def normalize_language(value) -> str:
    """One language as its English name, whatever spelling it arrived in.
    "" for something that is not a language ("language not required"). A name
    this table does not know is kept as written: better shown than lost."""
    import re
    raw = re.sub(r"<[^>]+>", "", str(value or "")).replace("*", "").strip()
    key = raw.casefold()
    if key in _LANGUAGE_NONE:
        return ""
    if key in _LANGUAGE_ALIASES:
        return _LANGUAGE_ALIASES[key]
    # "Spanish - Spain", "Portuguese - Brazil": the language is what precedes
    # the region. A written-out Chinese script keeps its script, above.
    head = re.split(r"\s+[-–—]\s+|\s*\(", raw, maxsplit=1)[0].strip()
    hk = head.casefold()
    if hk in _LANGUAGE_ALIASES and hk not in ("chinese",):
        return _LANGUAGE_ALIASES[hk]
    return raw


MAX_LANGUAGES = 40              # on one game
MAX_LANGUAGE_CHARS = 40         # in one name


def clean_custom_language(value) -> str:
    """A language the person typed, as it will be kept: the name of a known one in its English form
    (what the sources give), anything else as written - one line, no markup, not too long. "" when it
    is nothing (or "no language")."""
    import re
    raw = re.sub(r"<[^>]*>", "", str(value or ""))              # (tags go whole; a stray < or > goes alone)
    raw = re.sub(r"[\x00-\x1f\x7f<>]", " ", raw)
    name = normalize_language(" ".join(raw.split()))
    if len(name) > MAX_LANGUAGE_CHARS:
        name = name[:MAX_LANGUAGE_CHARS].rstrip()
    return name[:1].upper() + name[1:]          # ("klingon" -> "Klingon"; the rest as typed)


def known_languages(extra=()) -> list:
    """The languages to offer when one is added to a game: the ones the sources name, then every one
    any game in the library lists (so a language added by hand once is there for the next game), then
    *extra*. English names, each once, in that order."""
    out, seen = [], set()

    def add(name):
        key = str(name or "").casefold()
        if key and key not in seen:
            seen.add(key)
            out.append(str(name))

    for name in _LANGUAGE_ALIASES.values():
        add(name)
    try:
        mine = sorted({x for g in get_library().all_games() for x in (getattr(g, "languages", None) or [])},
                      key=str.casefold)
    except Exception:
        mine = []                   # (no library yet: only the sources' names)
    for name in mine:
        add(name)
    for name in extra:
        add(name)
    return out


def language_merge_key(lang: str) -> str:
    """The key two spellings of one language share (case-insensitive)."""
    return normalize_language(lang).casefold()


def normalize_languages(values) -> list:
    """Languages as English names, each once, English first when present —
    the one the badge and the preview lead with. The rest keep the order the
    source gave them."""
    out, seen = [], set()
    for v in (values or []):
        name = normalize_language(v)
        key = name.casefold()
        if name and key not in seen:
            seen.add(key)
            out.append(name)
    if "English" in out:
        out.remove("English")
        out.insert(0, "English")
    return out


# Folders an engine keeps its runtime in, one level below the install: Bakin's
# player is "<install>/data/bakinplayer.exe". The folder that NAMES the release
# is the one above them.
_RUNTIME_SUBDIRS = frozenset({"data", "bin", "lib", "lib64"})


def install_folder_of(exe_path: str):
    """The folder that names the release an executable belongs to: its own
    folder, or the one above when it sits in an engine's runtime subfolder
    ("<install>/data/bakinplayer.exe"). A Path, or None for an empty/odd path."""
    try:
        from core.exe_stems import unreal_install_root
        root = unreal_install_root(exe_path)             # (<install>/<Project>/Binaries/Win64/<Project>-Win64-Shipping.exe: the install is three levels up)
        if root is not None:
            return root
        folder = Path(exe_path).parent
        if folder.name.lower() in _RUNTIME_SUBDIRS and folder.parent != folder                 and folder.parent.name:
            folder = folder.parent
        return folder if folder.name else None
    except (OSError, ValueError, TypeError):
        return None


def _program_key(path: str) -> str:
    import os as _os
    p = (path or "").strip()
    return _os.path.normcase(_os.path.normpath(p)) if p else ""


def manual_version(overrides, exe_path: str = "") -> str:
    """The version typed by hand for *exe_path* in *overrides* (GameEntry.version_overrides), or ""."""
    want = _program_key(exe_path)
    for path, version in (overrides or {}).items():
        if _program_key(path) == want and str(version or "").strip():
            return str(version).strip()
    return ""


def game_version(entry, exe_path: str = None) -> str:
    """The version a game shows for *exe_path* (its own program when None): the one typed by hand for that program,
    else the one its folders or the exe's name carry (core.save_detector.find_version_near), else ""."""
    exe = getattr(entry, "exe_path", "") if exe_path is None else exe_path
    typed = manual_version(getattr(entry, "version_overrides", None), exe or "")
    if typed:
        return typed
    if not exe:
        return ""
    from core.save_detector import find_version_near
    return find_version_near(exe)


def derive_exe_version_label(path: str) -> str:
    """A short label for an exe *path* — the install folder's name with
    release noise stripped but the version kept, e.g. "Some Title v1.2.3"
    out of a folder like "[GOG] Some Title v1.2.3-CODEX". Same raw source
    GameEntry.record_exe_hints already treats as "where a release keeps its
    code and version" (the install folder), run through the one existing
    clean-but-keep-the-version helper so it reads like a version, not a raw
    folder name. Module-level (not a GameEntry method) so the Add/Edit Game
    dialog can preview a label before an entry even exists yet."""
    folder = install_folder_of(path)
    raw = folder.name if folder is not None else ""
    if not raw:
        return ""
    try:
        from core.constants import strip_dlsite_code
        from core.game_sources.common import _strip_release_noise
        # DLsite codes come off first, bracketed or not — _strip_release_noise
        # on its own only catches a BRACKETED one ("[RJ123456]"); a bare
        # leading "RJ123456 Some Title v1.0" would otherwise sail through
        # whole, unlike every other game whose code happens to be bracketed.
        label = _strip_release_noise(strip_dlsite_code(raw), drop_version=False)
        # _strip_release_noise reads "-" and "_" as word breaks, so "v0_7_1EA" comes out
        # as "v0 7 1EA" - a different-looking version. Put the marker back as written.
        from core.constants import extract_version_token
        import re as _re
        token = extract_version_token(raw)
        if token and _re.search(r"[-_]", token):
            label = label.replace(_re.sub(r"[-_]", " ", token), token)
        if not token:
            # The folder names no version, the program's file name may ("SomeGame_v1.1.exe"): two versions kept
            # in one folder are then told apart by it.
            exe_token = extract_version_token(Path(path).stem)
            if exe_token:
                label = f"{label} {exe_token}".strip()
        return label
    except Exception:
        return raw


def rebase_path_for_new_exe(old_exe: str, new_exe: str, path: str):
    """If *path* sits inside the OLD exe's directory tree at some ancestor
    level (a save folder kept alongside the game, e.g. "install/www/save"),
    return (rebased_path, relative_chain) locating the same relative spot
    under the NEW exe's tree — the same "reinstalled/moved" case the Add/Edit
    dialog already rebases by hand when its own exe field changes. Returns
    None when no such relationship is found — a save living somewhere
    unrelated to the install folder (AppData, Documents, …) doesn't move
    just because the exe did, and is already correct as-is.
    """
    try:
        old_exe_p = Path(old_exe).resolve()
        new_exe_p = Path(new_exe).resolve()
        p_path = Path(path).resolve()
    except (OSError, ValueError):
        return None
    old_parents = [old_exe_p.parent] + list(old_exe_p.parents)
    new_parents = [new_exe_p.parent] + list(new_exe_p.parents)
    for i, old_parent in enumerate(old_parents):
        if i >= len(new_parents):
            break
        new_parent = new_parents[i]
        if len(old_parent.parts) <= 1 or len(new_parent.parts) <= 1:
            break
        try:
            if p_path == old_parent or old_parent in p_path.parents:
                rel = p_path.relative_to(old_parent)
                return str(new_parent / rel), rel.as_posix()
        except Exception:
            continue
    return None


# ── Name history ─────────────────────────────────────────────────────────────
_EXE_SUFFIX_RE = None


def history_worthy(name: str) -> bool:
    """Whether *name* belongs in a game's name history: something that names
    the game. A generic executable name ("game", "Games.exe", "launcher") does
    not — it is what an exe is called whatever it starts, and a game without a
    name of its own already falls back to its install folder's."""
    import re
    global _EXE_SUFFIX_RE
    if _EXE_SUFFIX_RE is None:
        _EXE_SUFFIX_RE = re.compile(r"\.(exe|bat|cmd|lnk|url|sh|appimage|x86_64)$", re.IGNORECASE)
    n = _EXE_SUFFIX_RE.sub("", (name or "").strip()).strip()
    if not n:
        return False
    try:
        from core.exe_stems import stem_in
        from core.save_detector import GENERIC_EXE_STEMS, _CONTAINER_DIR_NAMES
        # "games" is a folder that holds games, not an executable stem, but as
        # a name it is just as empty.
        return not (stem_in(n, GENERIC_EXE_STEMS) or n.casefold() in _CONTAINER_DIR_NAMES)
    except Exception:
        return True


def merge_name_histories(*lists, current: str = "") -> list:
    """Name histories joined into one: every name once, in the order first
    seen (older lists first), without the generic executable names. *current*
    is always kept, and last — the same shape GameEntry.name_history has."""
    out: list = []
    seen: set = set()
    for names in lists:
        for n in (names or []):
            n = (n or "").strip()
            if n and n != current and n.casefold() not in seen and history_worthy(n):
                seen.add(n.casefold())
                out.append(n)
    if current:
        out.append(current)
    return out


def reference_history(*lists, current: str = "") -> list:
    """The name history an index row carries: merge_name_histories, or nothing
    at all for a game that never changed its name — its one name is already the
    row's game_name, and a list saying only that would make every row of every
    game look changed the first time it was written."""
    merged = merge_name_histories(*lists, current=current)
    return merged if len(merged) > 1 else []


def version_save_paths(version_exe: str, primary_exe: str, save_paths) -> list:
    """The save locations that belong to ONE exe version of a game — the ones
    that sit in that version's own install folder, found where the game keeps
    them ("install/www/save").

    A path already inside the version's folder is its own. A path inside the
    PRIMARY's folder is read against the version's (rebase_path_for_new_exe)
    and kept only when that spot exists on disk. Anything else — a profile
    folder, a location both versions share — is not this version's to claim,
    and is left out.
    """
    import os
    out: list = []
    try:
        vdir = Path(version_exe).resolve().parent
    except (OSError, ValueError):
        return out
    for raw in (save_paths or []):
        mine = None
        try:
            resolved = Path(raw).resolve()
            if resolved == vdir or vdir in resolved.parents:
                mine = str(raw)
        except (OSError, ValueError):
            pass
        if mine is None and primary_exe:
            rebased = rebase_path_for_new_exe(primary_exe, version_exe, raw)
            if (rebased and os.path.normcase(rebased[0]) != os.path.normcase(str(Path(raw)))
                    and Path(rebased[0]).exists()):
                mine = rebased[0]
        if mine and mine not in out:
            out.append(mine)
    return out


def build_split_entry(version_exe: str, primary_exe: str, save_paths) -> "GameEntry":
    """A library entry for one exe version that turned out to be a different
    game: its executable, its own save location when it has one, and a name
    taken fresh from the executable — nothing else. Not the tags, cover,
    description, languages or reviews of the game it was tracked under, and no
    backups: none of that is known to belong to it."""
    from core.constants import get_folder_name_for_save
    from core.machine import get_machine_id
    from core.save_detector import display_name_for_added_file
    name = display_name_for_added_file(version_exe)
    paths = version_save_paths(version_exe, primary_exe, save_paths)
    entry = GameEntry(
        name=name,
        exe_path=version_exe,
        save_paths=paths,
        save_paths_confirmed=bool(paths),
        # Without a location of its own the saves are found by the ordinary
        # auto-detection after the first session, like any newly added game.
        requires_confirmation=not paths,
        machine_id=get_machine_id(),
        computed_folder_name=get_folder_name_for_save(name, version_exe, ""),
    )
    entry.record_name(name)
    entry.record_exe_hints(version_exe)
    return entry


def path_has_content(target: Path) -> bool:
    """True when *target* already holds something real — a non-empty
    directory, or a file with actual bytes in it. Shared by every "is this
    rebase target actually empty?" check (rebase_targets_have_existing_saves,
    and main_window's own carry-the-save-data-across-a-move step) so they
    agree on what "empty" means."""
    try:
        if target.is_dir():
            return any(target.iterdir())
        if target.is_file():
            return target.stat().st_size > 0
    except OSError:
        pass
    return False


def copy_save_data(old_path: Path, new_path: Path, force: bool = False) -> bool:
    """Carry the save data at *old_path* over to *new_path*.

    A rebase only ever repoints SaveSync's own tracking and never touches a
    file; this is the step that makes a move real for the player too. Never
    overwrites: a *new_path* that already holds something is left alone unless
    *force* — set only by an explicit "yes, overwrite" answer, never on its own
    say-so. Shared by every flow that moves a game onto another install (the
    in-game overlay's transfer and the Add/Edit dialog's replace / switch), so
    "what counts as carried" is one answer. Returns True when data was copied.
    """
    import shutil
    try:
        if not old_path.exists():
            return False
        if not force and path_has_content(new_path):
            return False
        if old_path.is_dir():
            if not any(old_path.iterdir()):
                return False
            shutil.copytree(old_path, new_path, dirs_exist_ok=True)
            return True
        if old_path.is_file() and old_path.stat().st_size > 0:
            new_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(old_path, new_path)
            return True
    except OSError as e:
        logger.warning(f"Could not carry save data from {old_path} to {new_path}: {e}")
    return False


def _save_files(root: Path) -> dict:
    """{relative path: file} of what *root* holds ("" for a single file)."""
    if root.is_file():
        return {"": root}
    return {p.relative_to(root).as_posix(): p for p in root.rglob("*") if p.is_file()}


# The digests worked out lately, by (path, size, modified): a file that is as it was is not read again.
# Comparing two folders of saves reads every file of both, and is asked when a version is picked and again
# when the dialog is saved (and every time the same version is picked again).
_DIGESTS: dict = {}
_DIGESTS_KEEP = 4096
_digests_lock = threading.Lock()


def _save_digest(p: Path) -> str:
    import hashlib
    st = p.stat()
    key = (str(p), st.st_size, st.st_mtime_ns)
    with _digests_lock:
        got = _DIGESTS.get(key)
    if got is not None:
        return got
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    got = h.hexdigest()
    with _digests_lock:
        if len(_DIGESTS) >= _DIGESTS_KEEP:
            for old in list(_DIGESTS)[:_DIGESTS_KEEP // 4]:      # (the oldest quarter: dicts keep their order)
                del _DIGESTS[old]
        _DIGESTS[key] = got
    return got


def _same_file(a: Path, b: Path) -> bool:
    return a.stat().st_size == b.stat().st_size and _save_digest(a) == _save_digest(b)


def save_data_covered(old_path: Path, new_path: Path) -> bool:
    """True when everything *old_path* holds is already in *new_path*, byte for byte
    (compared by content hash; what only *new_path* has does not matter). Switching to
    a version that holds every save of the one being left has nothing to carry - the
    question is only worth asking when something would actually be brought across or
    replaced. (After a merge the target holds the old saves plus its own, so it is
    covered and the question does not come back.)"""
    try:
        fb = _save_files(new_path)
        for rel, pa in _save_files(old_path).items():
            pb = fb.get(rel)
            if pb is None or not _same_file(pa, pb):
                return False
        return True
    except OSError:
        return False   # cannot read one side: treat as not covered, ask


def merge_save_data(old_path: Path, new_path: Path) -> "tuple[bool, Optional[Path]]":
    """Bring everything at *old_path* into *new_path* - the same carry as into an empty
    folder (copy_save_data), onto a folder that already has saves: a MERGE. Every file
    of *old_path* ends up in *new_path*; a file with the same name is replaced; files
    that only *new_path* has stay where they are. Nothing is removed, so the player finds
    all the saves they had - and a game's own config next to them cannot take the others
    with it.

    The files about to be replaced were never backed up (the folder is not among the
    game's tracked paths until now), so those - only those - are copied aside first, next
    to the folder, as ``<name>.pre-switch-<stamp>`` under their own relative paths. If
    that copy cannot be made nothing is touched. A backup is deliberately NOT used: a
    fresh backup of the other version's saves would become the game's newest, and the
    merged state would then read as an older one coming back.

    Returns ``(ok, aside)``: whether the merge happened and where the replaced files went
    (None when none was replaced)."""
    import shutil
    from datetime import datetime as _dt
    try:
        if not path_has_content(old_path):
            return False, None
        replaced = []
        if path_has_content(new_path):
            fb = _save_files(new_path)
            replaced = [rel for rel, pa in _save_files(old_path).items()
                        if rel in fb and not _same_file(pa, fb[rel])]
        aside = None
        if replaced:
            stamp = _dt.now().strftime("%Y%m%d_%H%M%S")
            aside = new_path.with_name(f"{new_path.name}.pre-switch-{stamp}")
            n = 1
            while aside.exists():
                aside = new_path.with_name(f"{new_path.name}.pre-switch-{stamp}-{n}")
                n += 1
            for rel in replaced:
                src = new_path / rel if rel else new_path
                dst = aside / rel if rel else aside
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
        return copy_save_data(old_path, new_path, force=True), aside
    except OSError as e:
        logger.warning(f"Could not merge save data from {old_path} to {new_path}: {e}")
        return False, None


def save_data_equal(a: Path, b: Path) -> bool:
    """True when *a* and *b* hold the same files with the same bytes.

    Compared by content hash (sha256), not by dates: a game that rewrites a
    save unchanged, or a copy made with a fresh mtime, is still the same save.
    Used to tell "this version already has its own DIFFERENT saves" (worth
    asking about) from "it has the very same ones" (nothing to ask).
    """
    import hashlib

    def _files(root: Path) -> dict:
        if root.is_file():
            return {"": root}
        return {p.relative_to(root).as_posix(): p for p in root.rglob("*") if p.is_file()}

    def _digest(p: Path) -> str:
        h = hashlib.sha256()
        with open(p, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()

    try:
        fa, fb = _files(a), _files(b)
        if set(fa) != set(fb):
            return False
        for rel, pa in fa.items():
            pb = fb[rel]
            if pa.stat().st_size != pb.stat().st_size:
                return False
            if _digest(pa) != _digest(pb):
                return False
        return True
    except OSError:
        return False   # cannot read one side: treat as different, ask


def rebase_targets_identical(old_exe: str, new_exe: str, save_paths) -> bool:
    """True when every rebase target that already holds saves holds the SAME
    ones as the location it was rebased from (content hash) — so moving onto
    it loses nothing and there is nothing to ask. False as soon as one differs,
    or has content while the old location has none to compare with."""
    if not old_exe or not save_paths:
        return False
    seen = False
    for p in save_paths:
        hit = rebase_path_for_new_exe(old_exe, new_exe, p)
        if hit is None or not path_has_content(Path(hit[0])):
            continue
        seen = True
        if not path_has_content(Path(p)) or not save_data_equal(Path(p), Path(hit[0])):
            return False
    return seen


def rebase_targets_have_existing_saves(old_exe: str, new_exe: str, save_paths) -> bool:
    """True when rebasing *save_paths* from *old_exe* to *new_exe* would land
    on a location that already has its OWN save content — a genuine second,
    independent save history (e.g. the "new" version has already been played
    a while under live tracking), not just an empty reinstall target. Used to
    decide whether transferring save tracking onto the new exe needs a
    confirmation first, or can happen automatically like the ordinary case.
    """
    if not old_exe or not save_paths:
        return False
    for p in save_paths:
        hit = rebase_path_for_new_exe(old_exe, new_exe, p)
        if hit is None:
            continue
        if path_has_content(Path(hit[0])):
            return True
    return False


VALID_SYNC_STATUSES = frozenset(
    {"synced", "pending", "conflict", "local_only", "cloud_only", "no_saves"}
)

# ── Ratings ─────────────────────────────────────────────────────────────────
# Quarter-star granularity: fine enough that "not quite four stars" can be
# said, coarse enough that a star can still be drawn for it.
RATING_STEP = 0.25
RATING_MAX = 5.0
RATING_MIN = RATING_STEP      # zero means "no rating", not "worthless"


def quantize_rating(value) -> float:
    """A rating snapped to the quarter-star grid, or 0.0 when there is none.

    Out-of-range and unparseable values collapse to 0.0 rather than being
    clamped to a star count nobody chose — a review carrying junk should
    read as unrated, not as one star.
    """
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 0.0
    if v <= 0:
        return 0.0
    v = min(v, RATING_MAX)
    return round(round(v / RATING_STEP) * RATING_STEP, 2)


def review_rating(review) -> float:
    """The quantized rating of one review dict."""
    if not isinstance(review, dict):
        return 0.0
    return quantize_rating(review.get("rating"))


def review_vote_count(review) -> int:
    """How many underlying votes one stored review represents.

    Aggregate store scores (Steam percent-positive, VNDB Bayesian average)
    carry ``vote_count`` so a single row is not counted as one opinion.
    Individual reviews (user, DLsite, …) count as 1 when they say anything.
    """
    if not isinstance(review, dict):
        return 0
    try:
        n = int(review.get("vote_count") or 0)
    except (TypeError, ValueError):
        n = 0
    if n > 0:
        return n
    if review_rating(review) > 0 or (review.get("text") or "").strip():
        return 1
    return 0


def reviews_display_count(reviews) -> int:
    """Total extracted opinions for UI counters (preview, merge chip, button)."""
    return sum(review_vote_count(r) for r in (reviews or []))


def review_identity(review) -> str:
    """Stable key for one review, so a site's many user reviews do not
    collapse into a single slot.

    Preference order:
      1. source + site id (DLsite's member_review_id, …)
      2. source alone for single-verdict sites (Steam/VNDB — one score each)
      3. source + reviewer + text head, for everything else (including the
         user's own reviews, which all carry source "user")
    """
    if not isinstance(review, dict):
        return ""
    src = str(review.get("source") or "").strip()
    rid = str(review.get("id") or "").strip()
    if src and rid:
        return f"{src}:{rid}"
    if src in ("steam", "vndb", "itch"):
        return src
    who = str(review.get("reviewer") or "").strip()
    text = str(review.get("text") or "").strip()[:80]
    return f"{src}|{who}|{text}"


@dataclass
class GameEntry:
    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    name: str = ""
    exe_path: str = ""
    save_paths: list[str] = field(default_factory=list)
    # Subset of save_paths the user deselected during a save confirmation
    # (ui/dialogs/auto_scan_dialog.py). Deselecting a path no longer removes
    # it from save_paths outright — it stays visible/re-selectable in the
    # normal path list, just skipped when an actual backup runs. Contrast
    # with a *deleted* path (trash icon in that same dialog), which is
    # removed from save_paths entirely and instead recorded in
    # cloud_metadata['ignored_paths'] under Settings/Preferences per game,
    # since there's no ordinary UI to bring a deleted path back otherwise.
    excluded_save_paths: list[str] = field(default_factory=list)
    last_played: Optional[str] = None      # ISO datetime
    date_added: Optional[str] = None       # ISO datetime — stamped once in Library.add_game()
    playtime_seconds: int = 0              # Total playtime in seconds
    last_session_seconds: int = 0          # Duration of the most recent play session
    last_synced: Optional[str] = None      # ISO datetime
    last_backed_up: Optional[str] = None   # ISO datetime
    sync_status: str = "local_only"        # synced|pending|conflict|local_only|cloud_only|no_saves
    auto_added: bool = True
    suppressed_overlay: bool = False
    save_paths_confirmed: bool = False   # True once user has confirmed/chosen save paths
    icon_path: Optional[str] = None
    cover_focus: str = "center"            # 3x3 grid position for cover cropping (top-left, top-center, top-right, center-left, center, center-right, bottom-left, bottom-center, bottom-right)
    machine_id: Optional[str] = None       # last backup machine
    cloud_metadata: dict = field(default_factory=dict)
    # Per-game backup settings
    auto_backup_enabled: bool = True       # use global setting when True
    backup_interval_sec: int = 600         # backup every N seconds while playing (default 10 min)
    # Auto-detection tracking
    detection_method: Optional[str] = None  # 'live_tracking', 'general_scan', 'filesystem', 'manual'
    requires_confirmation: bool = False     # True if auto-detected paths need user confirmation
    # User organisation
    category: str = ""                      # folder path (e.g. "RPG/JRPG")
    description: str = ""                   # user notes / game description
    tags: list[str] = field(default_factory=list)  # user-defined tags
    # Languages the game supports, as English names (see normalize_languages).
    # Filled by a web search, or added and removed by hand in the add/edit panel.
    languages: list[str] = field(default_factory=list)
    # The version typed by hand in the add/edit panel, for the program it was typed for: {exe path: version}
    # ("" for a game with no program). It wins over the one read off the folders and the exe's name - which
    # finds nothing, or the wrong thing, for some releases. Per program, not per game: another install of the
    # game (another PC, another version kept) shows its own. See game_version.
    version_overrides: dict = field(default_factory=dict)
    # Game metadata
    developer: str = ""                     # developer / team name
    release_year: str = ""                  # e.g. "2024" or "2024-03-15"
    store_url: str = ""                     # link to store page / official site
    info_source: str = ""                   # source of API metadata (e.g. 'steam', 'itch', 'web')
    # External launcher integration
    appid: Optional[str] = None             # Steam appid, Epic game ID, etc.
    # Store original folder name for recovering old backups/sync data if name changes
    computed_folder_name: Optional[str] = None
    # History of all names this game has had (most recent last).
    # Lets the app find old backup/sync folders when the user renames the game.
    name_history: list[str] = field(default_factory=list)
    # Actual past computed_folder_name values (most recent last). Unlike
    # name_history (display names), these preserve any disambiguation suffix
    # (e.g. "Alpha_2") that get_folder_name_for_save can't reconstruct from a
    # name, so save/backup migration can still find data after a later rename.
    folder_history: list[str] = field(default_factory=list)
    # A save destination registered by hand that could not be anchored yet:
    # the chain relative to the game ("www/save") plus the folder name that
    # identifies the game on disk. Kept so the entry can be re-anchored when
    # the game is (re)installed — possibly somewhere else entirely, since the
    # destination RELATIVE to the game never changes.
    pending_save_chain: str = ""
    pending_save_anchor: str = ""
    # The same destination, kept AFTER it resolves: "www/save" describes where
    # this game's saves live relative to it, and that stays true across
    # reinstalls and across machines. Recorded on every backup so a restore
    # elsewhere can rebase even when the backup carries no executable.
    save_chain: str = ""
    # The same thing, but per save path: {path: chain}. save_chain above can
    # only hold one, and a game can perfectly well have two hand-added folders
    # with different destinations — a copy of "www/save" and a copy of
    # "AppData/Roaming/…". With one field the second destination was simply
    # dropped, silently, and those saves could only ever be put back where
    # they came from.
    #
    # A dict rather than a parallel list on purpose: save_paths is edited from
    # several places (the confirmation dialog removes entries), and positional
    # lists drift apart the first time one of them does. A stale key costs
    # nothing.
    save_path_chains: dict = field(default_factory=dict)
    # Additional exe paths this game is also known to run from — a reinstall
    # to a new folder, a second build, a different storefront copy. {path:
    # label}. exe_path above stays the PRIMARY path — everything that already
    # keys off it (get_by_exe, the monitor's _exe_lookup, …) is untouched;
    # this dict only holds the extra ones. Same "stale key costs nothing"
    # rationale as save_path_chains: a version whose install folder is gone
    # stays listed (and removable) rather than silently vanishing.
    exe_path_versions: dict = field(default_factory=dict)
    # One-shot: the user chose "keep local saves" for a game whose cloud folder
    # already holds another machine's data. The NEXT sync must be forced to
    # upload (local wins) — a plain "auto" sync could otherwise DOWNLOAD a
    # newer-mtime cloud copy and overwrite the local one. Cleared on the first
    # successful sync. "up" is additive (never deletes remote), so the other
    # machine's copy survives and stays restorable.
    pending_local_wins: bool = False
    # The names this game was found under, BEFORE they were cleaned up for
    # display: the release folder with its code and version still attached
    # ("[RJ01234] Some Title v1.0"), the executable's own stem, and so on.
    #
    # The display name drops that decoration on purpose — it is noise in a
    # library — but it is the most specific identifier the game has, and it is
    # the one that matches: a folder of saves kept under the full release name
    # and the game's install folder agree on it exactly, while the two tidied
    # titles may not. Kept as a hint, never shown.
    name_hints: list[str] = field(default_factory=list)
    # Which engine built this game — "unity", "rpgmaker", … as named in
    # core.engines.game_engine, or "" when nothing said. Persisted rather
    # than detected on demand for two reasons: detection reads the install
    # folder, which is gone once a game is uninstalled while the library
    # entry (and its backups) are not; and the user can correct it by hand,
    # which a value recomputed from disk would overwrite on the next look.
    engine: str = ""
    # User/web reviews, newest first. Each is a dict:
    #   rating   float, quarter-star steps, 0.25..5 (see quantize_rating)
    #   reviewer str,   who wrote it ("" = this user)
    #   text     str,   the review itself
    #   notes    str,   private remarks, not part of the review
    #   source   str,   where it came from ("user", or a web source id)
    #   at       str,   ISO datetime it was recorded
    # Dicts rather than a dataclass: entries written by an older version
    # simply lack keys, and every reader here treats a missing key as empty.
    reviews: list[dict] = field(default_factory=list)

    def record_path_chain(self, path: str, chain: str):
        """Remember where the saves in *path* belong."""
        if not path or not chain:
            return
        self.save_path_chains = dict(self.save_path_chains or {})
        self.save_path_chains[str(path)] = chain
        # Keep the single field filled for anything still reading it, and for
        # entries written before this one existed.
        if not self.save_chain:
            self.save_chain = chain

    def chain_for_path(self, path: str) -> str:
        """The chain recorded for *path*, or the entry's own as a fallback."""
        chains = self.save_path_chains or {}
        if not chains:
            return self.save_chain or ""
        direct = chains.get(str(path))
        if direct:
            return direct
        wanted = str(path).casefold()
        for known, chain in chains.items():
            if str(known).casefold() == wanted:
                return chain
        return self.save_chain or ""

    def all_chains(self) -> list:
        """Every chain this game knows about, per path and the single one."""
        out = [c for c in (self.save_path_chains or {}).values() if c]
        if self.save_chain and self.save_chain not in out:
            out.append(self.save_chain)
        return out

    def record_exe_version(self, path: str, label: str = ""):
        """Register *path* as an additional (non-primary) exe path this game
        is also known to run from. Not the wrapper of the game it already runs from (an Unreal game's launcher stub beside its packaged binary): that is the
        same program started through another, not another version. A 32-bit and a 64-bit build in one folder ARE versions, and are kept."""
        if not path or str(path).casefold() == (self.exe_path or "").casefold():
            return
        from core.exe_stems import is_unreal_wrapper_pair
        if self.exe_path and is_unreal_wrapper_pair(self.exe_path, path):
            return
        self.exe_path_versions = dict(self.exe_path_versions or {})
        # Reuse a case-variant key already stored here (same match rule as
        # remove_exe_version below) instead of adding a second dict entry
        # for what all_exe_paths()/remove_exe_version already treat as the
        # same path.
        wanted = str(path).casefold()
        key = next((p for p in self.exe_path_versions if str(p).casefold() == wanted),
                  str(path))
        self.exe_path_versions[key] = label or derive_exe_version_label(path)

    # Folder names that name no title: where a platform build lives. A hint like that matches every game built the same way.
    _GENERIC_HINTS = frozenset({"win64", "win32", "wingdk", "x64", "x86", "binaries", "bin"})

    def tidy_wrapper_versions(self) -> bool:
        """Take off the card what an earlier build recorded wrongly: extra "versions" that are only the wrapper of the game (an Unreal game's launcher stub beside
        its packaged binary), and name hints that are a platform folder (``Win64``). True when anything changed."""
        from core.exe_stems import is_unreal_wrapper_pair
        changed = False
        if self.exe_path and self.exe_path_versions:
            keep = {p: lbl for p, lbl in self.exe_path_versions.items() if not is_unreal_wrapper_pair(self.exe_path, p)}
            if len(keep) != len(self.exe_path_versions):
                self.exe_path_versions = keep
                changed = True
        if self.name_hints:
            keep_h = [h for h in self.name_hints if str(h).strip().casefold() not in self._GENERIC_HINTS]
            if len(keep_h) != len(self.name_hints):
                self.name_hints = keep_h
                changed = True
        return changed

    def remove_exe_version(self, path: str):
        """Drop *path* from the extra-versions list. Never touches the
        primary exe_path — that one is replaced via Overwrite instead."""
        if not self.exe_path_versions:
            return
        self.exe_path_versions = {
            p: lbl for p, lbl in self.exe_path_versions.items()
            if str(p).casefold() != str(path).casefold()
        }

    def all_exe_paths(self) -> list:
        """Every exe path this game is known to run from, as (path, label)
        tuples — the primary first, then every registered version. Stale
        (no-longer-existing) paths are kept, same as save_path_chains: a
        version whose install folder is gone should stay listed and
        removable, not silently disappear."""
        out: list = []
        seen: set[str] = set()
        if self.exe_path:
            out.append((self.exe_path, derive_exe_version_label(self.exe_path)))
            seen.add(self.exe_path.casefold())
        for p, lbl in (self.exe_path_versions or {}).items():
            key = str(p).casefold()
            if key in seen:
                continue
            seen.add(key)
            out.append((p, lbl or derive_exe_version_label(p)))
        return out

    def record_exe_hints(self, exe_path: str = ""):
        """Record the raw names an executable is found under.

        The install folder first — that is where a release keeps its code and
        version — then the executable's own stem, but only when it says
        something. "game.exe" says nothing, and recording it would make every
        RPG Maker title in the library answer to the name "game".
        """
        if not exe_path:
            return
        try:
            exe = Path(exe_path)
        except (OSError, ValueError):
            return
        folder = install_folder_of(exe_path)
        self.record_name_hint(folder.name if folder is not None else exe.parent.name)
        try:
            from core.save_detector import GENERIC_EXE_STEMS
            if exe.stem.strip().lower() not in GENERIC_EXE_STEMS:
                self.record_name_hint(exe.stem)
        except Exception:
            pass

    def record_name_hint(self, raw: str):
        """Remember a name as it was found, decoration and all."""
        raw = (raw or "").strip()
        if not raw:
            return
        if raw.casefold() not in {h.casefold() for h in self.name_hints}:
            self.name_hints.append(raw)

    def rated_reviews(self) -> list:
        """Reviews that actually carry a rating, in stored order."""
        return [r for r in (self.reviews or []) if review_rating(r) > 0]

    def average_rating(self) -> float:
        """Vote-weighted mean rating on the quarter-star grid; 0 if none.

        Aggregate store scores (Steam / VNDB) weigh by ``vote_count`` so
        300 Steam opinions and 32 VNDB votes are not averaged as two equal
        rows. Individual reviews weigh 1. Unrated (text-only) rows are
        left out instead of counting as zero.
        """
        rated = self.rated_reviews()
        if not rated:
            return 0.0
        total_w = 0
        acc = 0.0
        for r in rated:
            w = review_vote_count(r)
            if w <= 0:
                continue
            acc += review_rating(r) * w
            total_w += w
        if total_w <= 0:
            return 0.0
        return quantize_rating(acc / total_w)

    def __post_init__(self):
        if self.sync_status not in VALID_SYNC_STATUSES:
            logger.warning(f"Invalid sync_status '{self.sync_status}' for '{self.name}', resetting to 'local_only'")
            self.sync_status = "local_only"

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "GameEntry":
        entry = cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})
        # Migrate: ensure current name is in name_history
        if entry.name and entry.name not in entry.name_history:
            entry.name_history.append(entry.name)
        return entry

    def record_name(self, new_name: str):
        """Call whenever the game's display name changes.

        Keeps name_history up to date (no duplicates, most-recent last).
        Also updates computed_folder_name to reflect the new name so that
        future backups/syncs land in a folder named after the current title,
        while the old folder name is preserved in name_history for migration.
        """
        if not new_name:
            return
        # The name it is LEAVING goes on record first. An entry that was never
        # given a history (a game added straight from the overlay) holds only
        # its current name, so the first rename used to drop the old one — it
        # then survived only as a folder, never as a name.
        if (self.name and self.name != new_name and self.name not in self.name_history
                and history_worthy(self.name)):
            self.name_history.append(self.name)
        if new_name not in self.name_history:
            self.name_history.append(new_name)
        self.name = new_name
        # Recompute folder name based on the new name so the sync/backup
        # destination stays consistent with the current title.
        from core.constants import get_folder_name_for_save
        _old_folder = self.computed_folder_name
        self.computed_folder_name = get_folder_name_for_save(new_name, self.exe_path, self.id)
        # Preserve the ACTUAL previous folder (it may carry a disambiguation
        # suffix that get_folder_name_for_save can't reproduce from a name) so
        # save/backup migration can still locate and move the old data.
        if (_old_folder and _old_folder != self.computed_folder_name
                and _old_folder not in self.folder_history):
            self.folder_history.append(_old_folder)
        # A new title is a new remote move to make: the record of moves already
        # done (see SyncWorker._migrate_remote_folders) belonged to the old one,
        # and would otherwise stop a rename back to an earlier name from ever
        # migrating.
        if _old_folder != self.computed_folder_name and self.cloud_metadata:
            self.cloud_metadata = {k: v for k, v in self.cloud_metadata.items()
                                   if k != "remote_rehomed"}

    def mark_played(self, saves_changed: Optional[bool] = None):
        # NOTE: Callers mutate a copy then call update_game() which replaces
        # the entry under _lock, so no additional locking is needed here.
        # *saves_changed*: the answer to _saves_changed_since_sync(), for a caller that works under
        # the library's lock and has walked the save folders before taking it (the walk reads the
        # disk, and everything that reads the library would wait for it).
        from datetime import timezone
        self.last_played = datetime.now(timezone.utc).isoformat()
        # Only flag pending if saves actually changed since last sync.
        # Only move from "synced"; don't downgrade "conflict" or "local_only".
        if self.sync_status == "synced":
            changed = self._saves_changed_since_sync() if saves_changed is None else saves_changed
            if changed:
                self.sync_status = "pending"

    def _saves_changed_since_sync(self) -> bool:
        """Return True if any BACKUP-RELEVANT save file is newer than the
        last_synced timestamp. Files that would never be backed up (skip
        extensions, asset subdirs) and user-excluded paths are ignored —
        a game rewriting a log/cache in its save folder at boot must not
        flip the status to "pending" when nothing syncable changed.
        Falls back to True (conservative) when comparison cannot be made."""
        if not self.save_paths:
            return False
        if not self.last_synced:
            return True
        try:
            from dateutil.parser import parse as _parse_dt
            last_sync_ts = _parse_dt(self.last_synced).timestamp()
        except Exception:
            return True
        try:
            from core.backup import scan_relevant_save_mtimes, _declared_chain_dirs
            from core.registry_saves import is_registry_path
            excluded = set(self.excluded_save_paths or [])
            paths = [p for p in self.save_paths if p not in excluded]
            reg = [p for p in paths if is_registry_path(p)]
            fs = [p for p in paths if not is_registry_path(p)]
            ok, _, _ = scan_relevant_save_mtimes(
                fs,
                registry_paths=reg,
                chain_dirs=_declared_chain_dirs(self.id),
                stop_if_newer_than=last_sync_ts,
            )
            # ok=False means something newer than last_sync (or unreadable →
            # treat as changed). ok=True with a full walk means nothing newer.
            return not ok
        except Exception:
            return True

    def mark_backed_up(self, machine_id: str):
        from datetime import timezone
        self.last_backed_up = datetime.now(timezone.utc).isoformat()
        self.machine_id = machine_id

    def add_playtime(self, seconds: int):
        """Add playtime in seconds to the total."""
        if seconds > 0:  # guard against negative values from clock skew
            self.playtime_seconds += seconds

    def get_playtime_formatted(self) -> str:
        """Return total playtime formatted as human readable string."""
        return format_duration(self.playtime_seconds)

    def get_last_session_formatted(self) -> str:
        """Return the most recent session's duration, human readable."""
        return format_duration(self.last_session_seconds)


def format_duration(seconds: int) -> str:
    """Human-readable duration: '2d 3h 4m', '1h 5m', '12m', '< 1m'."""
    total = max(0, int(seconds or 0))
    days = total // 86400
    hours = (total % 86400) // 3600
    minutes = (total % 3600) // 60

    if days > 0:
        if hours > 0:
            return f"{days}d {hours}h {minutes}m"
        return f"{days}d {minutes}m"
    if hours > 0:
        return f"{hours}h {minutes}m"
    if minutes > 0:
        return f"{minutes}m"
    return "< 1m"


LIBRARY_SCHEMA_VERSION = 1


class LibraryManager(QObject):
    """Thread-safe game library CRUD with persistence."""
    game_added = Signal(object)       # GameEntry
    game_removed = Signal(str)        # game id
    game_updated = Signal(object)     # GameEntry
    library_loaded = Signal()
    # Fired once after begin_bulk()/end_bulk() — mass add/update without
    # per-entry UI rebuild storms (scan folder, Aggiunta multipla, …).
    bulk_finished = Signal()

    def __init__(self):
        super().__init__()
        self._lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._games: dict[str, GameEntry] = {}
        self._bulk_depth = 0
        self._save_timer = QTimer(self)          # debounce disk writes
        self._save_timer.setSingleShot(True)
        # Batch rapid update_game() calls; interval scales with the machine.
        from core.concurrency import config_write_debounce_ms
        self._save_timer.setInterval(config_write_debounce_ms())
        self._save_timer.timeout.connect(self._flush_save)
        self._load()

    def begin_bulk(self):
        """Suppress per-entry signals until matching ``end_bulk()``."""
        with self._lock:
            self._bulk_depth += 1

    def end_bulk(self):
        """Flush disk + notify UI once after a mass mutation."""
        with self._lock:
            self._bulk_depth = max(0, self._bulk_depth - 1)
            done = self._bulk_depth == 0
        if done:
            self._schedule_save()
            self.bulk_finished.emit()

    def _in_bulk(self) -> bool:
        with self._lock:
            return self._bulk_depth > 0

    def _load(self):
        if LIBRARY_FILE.exists():
            try:
                with open(LIBRARY_FILE, encoding="utf-8") as f:
                    envelope = json.load(f)
                if isinstance(envelope, list):
                    entries = envelope
                elif isinstance(envelope, dict):
                    version = envelope.get("schema_version", 1)
                    entries = envelope.get("games", [])
                    if version > LIBRARY_SCHEMA_VERSION:
                        logger.warning(f"Library schema v{version} > supported v{LIBRARY_SCHEMA_VERSION}")
                else:
                    entries = []
                with self._lock:
                    for d in entries:
                        g = GameEntry.from_dict(d)
                        self._games[g.id] = g
                logger.info(f"Loaded {len(self._games)} games from library")
                self.merge_tag_case_variants()
            except Exception as e:
                logger.error(f"Library load error: {e}")
        self.library_loaded.emit()

    def migrate_manual_path_stubs(self):
        """Turn hand-added save stubs into orphan backup indexes (no library row).

        Older builds stored Aggiungi-percorso folders as GameEntry (sometimes
        with hide_from_library). They must only live as backup index entries
        — same shape as cloud — and never as library games on their own.

        Call after BackupManager exists (not from LibraryManager.__init__).
        """
        stubs = []
        with self._lock:
            for g in self._games.values():
                no_exe = not (g.exe_path or "").strip()
                hand = not g.auto_added and g.save_paths_confirmed and bool(g.save_paths)
                # Legacy JSON may still carry hide_from_library on disk even
                # though the field is gone from GameEntry — from_dict drops it,
                # so detect stubs by the no-exe hand-added shape.
                if no_exe and hand:
                    stubs.append(copy.deepcopy(g))
        if not stubs:
            return 0
        try:
            from core.backup import get_backup_manager, _index_lock
            bm = get_backup_manager()
        except Exception:
            return 0
        removed = 0
        for g in stubs:
            try:
                existing = bm.get_backups_for_game(g.id)
                if existing:
                    with _index_lock:
                        for b in bm._index:
                            if b.game_id == g.id:
                                meta = dict(b.cloud_metadata or {})
                                meta["orphan"] = True
                                b.cloud_metadata = meta
                    try:
                        bm._save_game_index(g.id)
                    except Exception:
                        pass
                else:
                    from pathlib import Path as _P
                    valid = [p for p in (g.save_paths or []) if p and _P(p).exists()]
                    if valid:
                        chains = []
                        for p in valid:
                            chains.append(g.chain_for_path(p) or g.save_chain or "")
                        bm.create_backup(
                            game_id=g.id,
                            game_name=g.name or "Unknown",
                            save_paths=valid,
                            computed_folder_name=g.computed_folder_name,
                            force=True,
                            content_chains_override=chains,
                            save_chains_override=chains,
                            orphan=True,
                        )
                self.remove_game(g.id)
                removed += 1
            except Exception:
                logger.exception("Failed migrating stub %s", getattr(g, "id", ""))
        if removed:
            logger.info("Migrated %s hand-added stub(s) out of the library", removed)
        return removed

    def merge_tag_case_variants(self) -> int:
        """Unify tag variants ACROSS the library: every merge-key group
        ("2DCG"/"2dcg", "Adventure"/"adventure", "2D Game"/"2d-game")
        converges to its majority spelling (ties → first seen in library
        order), and per-game duplicate variants collapse into one. The key
        is tag_merge_key — case- AND separator-insensitive. Runs at load,
        so the catalog self-heals on startup; the UI keeps the same key
        matching as a safety net for data introduced mid-session (imports,
        cloud restores). Returns the number of games rewritten."""
        from collections import Counter
        with self._lock:
            variants: dict[str, Counter] = {}
            first_idx: dict[tuple, int] = {}
            i = 0
            for g in self._games.values():
                for t in (g.tags or []):
                    if not isinstance(t, str) or not t.strip():
                        continue
                    cf = tag_merge_key(t)
                    variants.setdefault(cf, Counter())[t] += 1
                    first_idx.setdefault((cf, t), i)
                    i += 1
            canon = {
                cf: max(cnt.items(),
                        key=lambda kv: (kv[1], -first_idx[(cf, kv[0])]))[0]
                for cf, cnt in variants.items()
            }
            changed = 0
            for g in self._games.values():
                if not g.tags:
                    continue
                seen: set = set()
                new: list = []
                for t in g.tags:
                    nt = canon.get(tag_merge_key(t), t) if isinstance(t, str) else t
                    key = tag_merge_key(nt) if isinstance(nt, str) else nt
                    if key in seen:
                        continue
                    seen.add(key)
                    new.append(nt)
                if new != g.tags:
                    g.tags = new
                    changed += 1
        if changed:
            logger.info(f"Merged tag case variants in {changed} game(s)")
            self._schedule_save()
        return changed

    def _schedule_save(self):
        """Marshal the timer start to the GUI thread (QTimer is not thread-safe)."""
        from PySide6.QtCore import QMetaObject, Qt
        QMetaObject.invokeMethod(
            self._save_timer, "start",
            Qt.ConnectionType.QueuedConnection,
        )

    def _flush_save(self):
        """Actually write to disk (called by timer or immediate path)."""
        with self._write_lock:
            try:
                with self._lock:
                    entries = [g.to_dict() for g in self._games.values()]
                envelope = {"schema_version": LIBRARY_SCHEMA_VERSION, "games": entries}
                from core import atomic_replace as _atomic_replace
                tmp_path = LIBRARY_FILE.with_suffix(".tmp")
                try:
                    with open(tmp_path, "w", encoding="utf-8") as f:
                        json.dump(envelope, f, indent=2)
                    _atomic_replace(tmp_path, LIBRARY_FILE)
                except Exception:
                    if tmp_path.exists():
                        try:
                            tmp_path.unlink()
                        except OSError:
                            pass
                    raise
            except Exception as e:
                logger.error(f"Library save error: {e}")

    def _save(self):
        """Immediate synchronous save (for critical ops like remove)."""
        from PySide6.QtCore import QMetaObject, Qt, QThread
        if QThread.currentThread() == self.thread():
            self._save_timer.stop()
        else:
            QMetaObject.invokeMethod(
                self._save_timer, "stop",
                Qt.ConnectionType.QueuedConnection,
            )
        self._flush_save()

    def all_games(self) -> list[GameEntry]:
        with self._lock:
            return [copy.deepcopy(g) for g in self._games.values()]

    def all_game_ids(self) -> set[str]:
        """Just the ids — no per-entry deepcopy, unlike all_games(). For a
        caller that only ever needs "is this id one of mine" (see
        BackupManager.library_game_ids, read on a 60s timer by the archive
        scheduler among others), copying every GameEntry to throw the
        object away and keep one string is pure waste that scales with
        the size of the library, not the size of the answer."""
        with self._lock:
            return set(self._games.keys())

    def get_by_id(self, gid: str) -> Optional[GameEntry]:
        with self._lock:
            entry = self._games.get(gid)
            if entry is None:
                return None
            return copy.deepcopy(entry)

    def get_by_exe(self, exe_path: str) -> Optional[GameEntry]:
        if not exe_path:
            return None
        try:
            exe = Path(exe_path).resolve()
        except OSError:
            return None
        with self._lock:
            for g in self._games.values():
                if g.exe_path:
                    try:
                        if Path(g.exe_path).resolve() == exe:
                            return copy.deepcopy(g)
                    except OSError:
                        continue
        return None

    def knows_exe(self, exe_path: str) -> bool:
        """True when *exe_path* is one of the programs of ANY game in the library: its main one, or one of the extra
        versions kept on the same card (see GameEntry.record_exe_version). get_by_exe only looks at the main one."""
        if not exe_path:
            return False
        try:
            exe = Path(exe_path).resolve()
        except OSError:
            return False
        with self._lock:
            for g in self._games.values():
                for p, _label in g.all_exe_paths():
                    try:
                        if Path(p).resolve() == exe:
                            return True
                    except OSError:
                        continue
        return False

    def all_known_exe_paths(self) -> list:
        """Every program path of every game: the main one and each extra version."""
        with self._lock:
            return [p for g in self._games.values() for p, _label in g.all_exe_paths()]


    def _resolved_folder_names(self, exclude_id: str = "") -> set:
        """Case-folded set of sync/backup folder names currently occupied by
        library entries OTHER than *exclude_id*.

        Windows folder names are case-insensitive, so comparisons are made on
        the case-folded value. Safe to call while already holding ``_lock``
        (it is an RLock)."""
        from core.constants import get_install_folder_name
        names = set()
        with self._lock:
            for gid, e in self._games.items():
                if gid == exclude_id:
                    continue
                fn = get_install_folder_name(
                    e.exe_path or "", e.name, e.id, e.computed_folder_name
                )
                if fn:
                    names.add(fn.casefold())
        return names

    def unique_folder_name(self, base: str, exclude_id: str = "", also_taken=None,
                           hint: str = "") -> str:
        """Return *base*, or ``base~<tag>`` when another library entry already
        occupies that sync/backup folder name.

        Two genuinely different games that share the same title would otherwise
        land in the same ``SaveSync/<name>`` folder and cross-contaminate. The
        tag disambiguates them, and is deliberately not a number — see
        core.constants.disambiguate_name for why ``base_2`` cannot be used for
        this. An already-free *base* is returned unchanged, so a name that is
        unique stays stable across calls.

        *also_taken* is an optional iterable of extra folder names to avoid
        (e.g. existing CLOUD folders): the caller can make the result unique
        against destinations beyond the local library. *hint* (an exe or save
        path) makes the tag repeatable for the same game."""
        if not base:
            return base
        taken = self._resolved_folder_names(exclude_id)
        if also_taken:
            taken = taken | {s.casefold() for s in also_taken if s}
        from core.constants import disambiguate_name
        return disambiguate_name(base, taken, hint=hint)

    def unique_display_name(self, base: str, exclude_id: str = "",
                            also_taken=None, hint: str = "") -> str:
        """Return *base*, or ``base~<tag>`` when another library entry already
        uses that display title (case-insensitive).

        Same scheme as ``unique_folder_name`` / keep-both, and for the same
        reason it is no longer ``base_2``: a numeric suffix on a TITLE is
        indistinguishable from a sequel, both to the reader and to the slug
        every name comparison in the app runs on. See
        core.constants.disambiguate_name.

        An already-free *base* is returned unchanged."""
        if not base:
            return base
        taken = {
            (g.name or "").casefold()
            for gid, g in self._games.items()
            if gid != exclude_id and (g.name or "").strip()
        }
        if also_taken:
            taken = taken | {s.casefold() for s in also_taken if s}
        from core.constants import disambiguate_name
        return disambiguate_name(base, taken, hint=hint)

    def folder_name_in_use_by_other(self, folder_name: str, exclude_id: str = "") -> bool:
        """True when a live entry OTHER than *exclude_id* currently resolves to
        *folder_name* (case-insensitive).

        Used by the rename/migration paths so a game never migrates saves/backups
        OUT of a folder that is still the active home of a different game."""
        if not folder_name:
            return False
        return folder_name.casefold() in self._resolved_folder_names(exclude_id)

    def add_game(self, entry: GameEntry) -> GameEntry:
        with self._lock:
            if not entry.date_added:
                from datetime import timezone
                entry.date_added = datetime.now(timezone.utc).isoformat()
            # Keep each game's sync/backup folder isolated: if another entry
            # already occupies this title's folder, append a numeric suffix.
            from core.constants import get_folder_name_for_save
            base = entry.computed_folder_name or get_folder_name_for_save(
                entry.name, entry.exe_path, entry.id
            )
            entry.computed_folder_name = self.unique_folder_name(base, entry.id)
            self._games[entry.id] = copy.deepcopy(entry)
            in_bulk = self._bulk_depth > 0
        if in_bulk:
            logger.info(f"Game added (bulk): {entry.name}")
            return copy.deepcopy(entry)
        self._schedule_save()
        self.game_added.emit(copy.deepcopy(entry))
        logger.info(f"Game added: {entry.name}")
        return copy.deepcopy(entry)

    def update_game(self, entry: GameEntry):
        with self._lock:
            self._games[entry.id] = copy.deepcopy(entry)
            in_bulk = self._bulk_depth > 0
        if in_bulk:
            return
        self._schedule_save()
        self.game_updated.emit(copy.deepcopy(entry))

    def notify_updated(self, game_id: str) -> Optional[GameEntry]:
        """Announce a game that was changed IN PLACE under ``_lock``.

        A handful of writers deliberately mutate ``self._games[id]`` directly
        rather than going through update_game(), because they are adding to a
        field (playtime) and a read-modify-write would clobber whatever a
        concurrent writer had put there meanwhile — the process monitor's
        end-of-session accounting is the main one. Those writers scheduled the
        save and stopped there, so the change reached disk but nothing on
        screen: the playtime and "last played" a session had just produced sat
        stale on the card until something else forced a rebuild. This is the
        missing half — same signal, same payload shape, same bulk suppression
        as update_game, without touching the entry again.

        Returns the snapshot that was emitted, or None if the game is gone.
        """
        with self._lock:
            live = self._games.get(game_id)
            if live is None:
                return None
            snapshot = copy.deepcopy(live)
            in_bulk = self._bulk_depth > 0
        if in_bulk:
            return snapshot
        self.game_updated.emit(copy.deepcopy(snapshot))
        return snapshot

    def update_game_fields(self, game_id: str, **fields) -> Optional[GameEntry]:
        """Atomically update specific fields on a game entry.

        Avoids the read-modify-write race of get_by_id() + update_game()
        where concurrent updates can overwrite each other.

        Returns a deep copy of the updated entry, or None if not found.
        During ``begin_bulk``/``end_bulk`` the per-entry ``game_updated``
        signal is suppressed (same as ``update_game``) so Backup Tutti does
        not rebuild the library UI once per game.
        """
        with self._lock:
            live = self._games.get(game_id)
            if live is None:
                return None
            for key, value in fields.items():
                if hasattr(live, key):
                    setattr(live, key, value)
            snapshot = copy.deepcopy(live)
            in_bulk = self._bulk_depth > 0
        if in_bulk:
            return snapshot
        self._schedule_save()
        self.game_updated.emit(copy.deepcopy(snapshot))
        return snapshot

    def remove_game(self, gid: str):
        with self._lock:
            if gid not in self._games:
                return
            gone = copy.deepcopy(self._games[gid])
            del self._games[gid]
        # The game leaves the library, not the archive: its card stays beside its saves, as it was at this
        # moment, with this machine marked as no longer having it (core.archive_games).
        try:
            from core.archive_games import store_entry
            store_entry(gone, installed=False)
        except Exception:
            logger.debug(f"Game card of {gone.name!r} not kept on removal", exc_info=True)
        self._save()
        self.game_removed.emit(gid)

    def find_by_process_name(self, process_name: str,
                              exe_path: str = "") -> Optional[GameEntry]:
        """Match a running process name to a library entry (unicode-safe).

        Priority:
        1. If *exe_path* is given, try an exact resolved-path match first.
           This disambiguates two games that share the same exe stem
           (e.g. two different games both called "launcher.exe").
        2. Exact stem match.
        3. Substring match only when the length difference is ≤ 2 chars.

        Steps 2 and 3 are name-based, so both reject a candidate whose own
        exe path is known to be a different (still existing) program — see
        is_different_program. Step 3 used to skip that test entirely, which
        let a process match a library entry whose exe merely has a
        near-identical name, purely on spelling.
        """
        from core.resolvers import fuzzy_slug as slug   # shared normalizer
        from core.resolvers import is_different_program

        # 1. Exact path match (most reliable)
        if exe_path:
            try:
                resolved = Path(exe_path).resolve()
                with self._lock:
                    games = list(self._games.values())
                for g in games:
                    if g.exe_path:
                        try:
                            if Path(g.exe_path).resolve() == resolved:
                                return copy.deepcopy(g)
                        except OSError:
                            pass
            except OSError:
                pass

        pname = slug(Path(process_name).stem)
        with self._lock:
            games = list(self._games.values())
        for g in games:
            if g.exe_path:
                stem = slug(Path(g.exe_path).stem)
                if not stem or not pname:
                    continue
                if stem == pname:
                    # Same stem but a different, still-existing path → a
                    # different game (two exes sharing a short name).
                    if is_different_program(g.exe_path, exe_path):
                        continue
                    return copy.deepcopy(g)
                shorter, longer = (stem, pname) if len(stem) <= len(pname) else (pname, stem)
                if shorter in longer and (len(longer) - len(shorter)) <= 2:
                    if is_different_program(g.exe_path, exe_path):
                        continue
                    return copy.deepcopy(g)
        return None


_library: LibraryManager | None = None
_library_lock = threading.Lock()


def get_library() -> LibraryManager:
    global _library
    if _library is None:
        with _library_lock:
            if _library is None:
                from PySide6.QtWidgets import QApplication
                if QApplication.instance() is None:
                    logger.warning("LibraryManager created before QApplication — QTimer will be re-parented on first use")
                _library = LibraryManager()
    return _library