"""
SaveSync - Configuration Transfer
Export/import full config (settings + library + credentials) between machines.
Supports local file export and cloud-based config sync.
"""
import base64
import hashlib
import json
import logging
import platform
import shutil
from datetime import datetime, timezone
from pathlib import Path
import threading
from typing import Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from core.library import GameEntry

from core.constants import (
    USER_DATA_DIR, CONFIG_FILE, LIBRARY_FILE, CONFIG_HISTORY_DIR,
)

logger = logging.getLogger(__name__)

CONFIG_TRANSFER_VERSION = 2
CLOUD_CONFIG_PATH = "SaveSync/savesync_config"
# Local snapshots created on export / upload / pre-import / pre-restore.
MAX_CONFIG_HISTORY = 5

# Keys that are machine-specific and should NOT be exported
_MACHINE_SPECIFIC_KEYS = frozenset({
    "machine_id",
    "last_cloud_config_hash",
    "last_cloud_config_import",
    "suppress_cloud_config_prompt",
    # Where THIS PC keeps its configuration on the provider, and what it last wrote there (core.config_sync).
    "config_separate_tag",
    "config_push_signature",
    "config_push_games",
    # The other PCs' titles this library does not have, as last taken in (core.config_sync): about THIS library.
    "config_sync_not_here",
    # The details of this library's games that differ from another PC's, and what the player kept (core.config_sync).
    "config_sync_details",
    # Per-machine schedule stamps — each install tracks its own last run. Every
    # one of them belongs here: a stamp that can be imported (or restored from
    # a snapshot, see restore_config_snapshot) resets that machine's schedule
    # to somebody else's moment, and the sweep it guards runs again.
    "auto_export_config_last",
    "backup_verify_last",
    "last_self_check",
    "backup_retention_sweep_last",
    "update_check_last",
    "update_check_interval_sec",
    "update_notified_version",
    # Answers about archive FOLDERS on this machine's disk.
    "archive_choices",
    # What THIS PC's display stack did when the overlay was shown over a game in exclusive fullscreen.
    "overlay_exclusive_deny",
    "overlay_window_deny",
    # Launch targets the player said yes to on THIS PC (core.launch_trust).
    # Never carried by an import: a file could otherwise approve its own.
    "launch_approved_targets",
    # Note: suppressed_overlay_apps and ignored_processes ARE exported so the
    # blocklist roams with the user.  On a machine where a path doesn't exist
    # it simply never matches — no harm done.
})

# Settings that never leave this machine and are never taken from another - an export, an import, the copy on the
# provider. The outer encryption of a .savesync file uses one key every installation shares (see
# _derive_transfer_key): anyone can make one, so a file must not be able to set where this PC's backups go (the
# providers and their logins), where its P2P traffic goes (proxy, Tor, the port, UPnP) or where received files land,
# nor switch off the update notice. Every "sync_*" key but sync_timeout is a provider's.
_NEVER_CROSSES_MACHINES = frozenset({
    "providers_connected", "provider_was_connected",
    "p2p_files_dir", "p2p_port", "p2p_upnp", "p2p_tls", "p2p_proxy", "p2p_tor",
    "p2p_proxy_host", "p2p_proxy_port", "p2p_proxy_local_dns",
    "p2p_friends_online", "p2p_friends_media", "p2p_friends_autolock_minutes",
    "check_for_updates",
})
_SHARED_SYNC_KEYS = frozenset({"sync_timeout"})


def crosses_machines(key: str) -> bool:
    """A setting that may travel between machines (export, import, the provider's copy)."""
    if key in _MACHINE_SPECIFIC_KEYS or key in _NEVER_CROSSES_MACHINES:
        return False
    return not (key.startswith("sync_") and key not in _SHARED_SYNC_KEYS)


# ── Export ──────────────────────────────────────────────────────────────────

def _config_content_hash(settings: dict, library: list, creds_export) -> str:
    """Hash the meaningful config content (ignoring timestamps/machine info)."""
    content = json.dumps({"s": settings, "l": library, "c": creds_export},
                         sort_keys=True, default=str)
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


# Last exported config hash — used to skip redundant exports
_last_export_hash: str = ""
_export_hash_lock = threading.Lock()


def export_config(include_credentials: bool = True,
                  skip_if_unchanged: bool = False) -> bytes | None:
    """Export full config as encrypted bytes (internal key, no passphrase).

    Returns None if *skip_if_unchanged* is True and config hasn't changed.
    """
    global _last_export_hash

    from core.config_manager import get_config
    from core.library import get_library
    from core.machine import get_machine_id

    all_settings = get_config().get_all()
    settings = {k: v for k, v in all_settings.items() if crosses_machines(k)}

    library = [g.to_dict() for g in get_library().all_games()]

    creds_export = None
    if include_credentials:
        try:
            from core.credentials import get_credential_store
            creds_export = get_credential_store().export_credentials()
        except Exception as e:
            logger.warning(f"Could not export credentials: {e}")

    if skip_if_unchanged:
        current_hash = _config_content_hash(settings, library, creds_export)
        with _export_hash_lock:
            if current_hash == _last_export_hash:
                return None
            _last_export_hash = current_hash

    payload = {
        "version": CONFIG_TRANSFER_VERSION,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "machine_id": get_machine_id(),
        "machine_name": platform.node(),
        "settings": settings,
        "library": library,
        "credentials_export": creds_export,
    }

    raw = json.dumps(payload, default=str).encode("utf-8")
    key = _derive_transfer_key()

    from core.credentials import encrypt_data
    return encrypt_data(raw, key)


def export_config_to_file(file_path: Path,
                          include_credentials: bool = True,
                          skip_if_unchanged: bool = False) -> bool | None:
    """Export config to a .savesync file.

    Returns True on success, False on error, None if skipped (unchanged).
    """
    try:
        encrypted = export_config(include_credentials,
                                  skip_if_unchanged=skip_if_unchanged)
        if encrypted is None:
            logger.info("Config file export skipped — no changes")
            return None
        encoded = base64.b64encode(encrypted)
        from core import atomic_replace as _atomic_replace
        tmp = file_path.with_suffix(".tmp")
        tmp.write_bytes(encoded)
        _atomic_replace(tmp, file_path)
        return True
    except Exception as e:
        logger.error(f"Config export failed: {e}")
        return False


# ── Import ──────────────────────────────────────────────────────────────────

def import_config_from_bytes(data: bytes) -> dict:
    """Decrypt and parse config export. Returns parsed dict.

    Raises ValueError on corrupt data.
    """
    key = _derive_transfer_key()
    from core.credentials import decrypt_data
    try:
        raw = decrypt_data(data, key)
    except Exception:
        raise ValueError("Corrupted or incompatible config data")

    parsed = json.loads(raw.decode("utf-8"))
    version = parsed.get("version", 1)
    if version > CONFIG_TRANSFER_VERSION:
        logger.warning(f"Config version {version} > supported {CONFIG_TRANSFER_VERSION}")
    return parsed


def import_config_from_file(file_path: Path) -> dict:
    """Read and decrypt a .savesync file.

    Raises ValueError on corrupt data or invalid file format.
    """
    try:
        encoded = file_path.read_bytes()
        encrypted = base64.b64decode(encoded)
    except Exception as e:
        raise ValueError(f"Invalid config file: {e}") from e
    return import_config_from_bytes(encrypted)


def preview_import(parsed: dict) -> dict:
    """Analyse parsed config and return a summary for the UI."""
    from core.config_manager import get_config
    from core.library import get_library

    current_settings = get_config().get_all()
    current_games = {g.name.lower(): g for g in get_library().all_games()}

    imported_settings = parsed.get("settings", {})
    imported_library = parsed.get("library", [])

    # Settings diff
    settings_diff = []
    for k, v in imported_settings.items():
        if not crosses_machines(k):
            continue                # (never applied: see _NEVER_CROSSES_MACHINES)
        if current_settings.get(k) != v:
            settings_diff.append(k)

    # Library analysis
    games_new = []
    games_existing = []
    games_invalid_paths = []
    for gd in imported_library:
        name = gd.get("name", "")
        name_lower = name.lower()
        if name_lower in current_games:
            games_existing.append(name)
        else:
            games_new.append(name)
        # Check paths
        exe = gd.get("exe_path", "")
        saves = gd.get("save_paths", [])
        has_valid = False
        # (a share's path is never touched: asking whether it exists signs in to that computer - see is_unc_path)
        from core.launch_trust import is_unc_path as _is_unc
        if exe and not _is_unc(exe) and Path(exe).exists():
            has_valid = True
        from core.registry_saves import is_registry_path as _is_reg
        for sp in saves:
            # Registry entries count as valid: they are user-relative
            # pointers, meaningful on any machine.
            if sp and (_is_reg(sp) or (not _is_unc(sp) and Path(sp).exists())):
                has_valid = True
                break
        if not has_valid and (exe or saves):
            games_invalid_paths.append(name)

    is_identical = (not settings_diff and not games_new
                    and not parsed.get("credentials_export"))

    return {
        "source_machine": parsed.get("machine_name", "?"),
        "source_machine_id": parsed.get("machine_id", ""),
        "exported_at": parsed.get("exported_at", ""),
        "settings_diff": settings_diff,
        "games_new": games_new,
        "games_existing": games_existing,
        "games_invalid_paths": games_invalid_paths,
        "has_credentials": parsed.get("credentials_export") is not None,
        "is_identical": is_identical,
        # another PC's file: its titles are not added here, and this PC's paths are kept (apply_import_chosen)
        "from_other_pc": not from_this_machine(parsed),
    }


def apply_import(
    parsed: dict,
    import_settings: bool = True,
    import_library: bool = True,
    import_credentials: bool = True,
    merge_strategy: str = "keep_local",
    machine_paths: bool = True,
    add_missing: bool = True,
    _snapshot: bool = True,
) -> dict:
    """Apply an imported config. Returns summary dict.

    merge_strategy: "keep_local" | "prefer_imported" | "merge"

    machine_paths: False when the file comes from ANOTHER PC that this one is being kept in step with (core.config_sync):
    where a game lives is that PC's business - the same games may sit on D: there and on C: here - so a game this library
    already has keeps every path and every provider record it has (nothing is added, nothing is cleared, even a folder
    that does not exist right now: a drive that is unplugged, a game not yet started), and a game it lacks comes in
    with only the paths that exist on this PC.

    add_missing: False when keeping in step with another PC: a title this library lacks is NOT added - being in a
    library is being installed on that computer, and the other PC's library says nothing about this one. Those
    titles are returned in summary["not_in_library"] (their entries) for the caller to do with as it sees fit
    (core.config_sync: the cards of the games that are Not installed here).
    """
    from core.config_manager import get_config
    from core.library import get_library, GameEntry

    # Safety snapshot before making changes (*_snapshot* False: the caller took it - one import, one snapshot)
    if _snapshot:
        save_config_snapshot("pre_import")

    summary = {
        "settings_applied": 0,
        "games_added": 0,
        "games_merged": 0,
        "credentials_imported": False,
        "paths_cleared": [],
        "not_in_library": [],
    }

    config = get_config()
    lib = get_library()

    # ── Settings ────────────────────────────────────────────────────────
    if import_settings:
        imported_settings = parsed.get("settings", {})
        from core import folder_tree
        for k, v in imported_settings.items():
            if not crosses_machines(k):
                continue            # (a file never sets these: see _NEVER_CROSSES_MACHINES)
            if k in (folder_tree.FOLDERS_KEY, folder_tree.DELETED_KEY):
                continue            # (merged below, not replaced: see core.folder_tree)
            config.set(k, v)
            summary["settings_applied"] += 1
        # The Library's folders are merged, not replaced: a folder only this PC has stays, the games follow a
        # rename or a move, and come out of a folder the file deleted.
        if folder_tree.apply_remote(imported_settings.get(folder_tree.FOLDERS_KEY) or [],
                                    imported_settings.get(folder_tree.DELETED_KEY) or {}):
            summary["settings_applied"] += 1
        config.save()

    # ── Library ─────────────────────────────────────────────────────────
    if import_library:
        current_by_name = {g.name.lower(): g for g in lib.all_games()}
        imported_library = parsed.get("library", [])

        for gd in imported_library:
            name = gd.get("name", "")
            name_lower = name.lower()

            existing = current_by_name.get(name_lower)
            if existing:
                # Merge into existing game
                _merge_game(existing, gd, merge_strategy, machine_paths=machine_paths)
                _drop_remote_paths(existing)
                cleared = _clear_invalid_paths(existing) if machine_paths else False
                if cleared:
                    summary["paths_cleared"].append(name)
                lib.update_game(existing)
                summary["games_merged"] += 1
            elif not add_missing:
                summary["not_in_library"].append(gd)
            else:
                # Add as new game with fresh ID
                new_entry = GameEntry.from_dict(gd)
                import uuid
                new_entry.id = str(uuid.uuid4())
                _drop_remote_paths(new_entry)
                cleared = _clear_invalid_paths(new_entry)
                if not machine_paths:
                    _drop_foreign_paths(new_entry)
                if cleared:
                    summary["paths_cleared"].append(name)
                lib.add_game(new_entry)
                summary["games_added"] += 1

    # ── Credentials ─────────────────────────────────────────────────────
    # Only import credentials on the same machine — they are encrypted
    # with machine-specific keys and won't work on a different machine.
    if import_credentials and parsed.get("credentials_export"):
        from core.machine import get_machine_id
        source_machine = parsed.get("machine_id", "")
        if source_machine == get_machine_id():
            try:
                from core.credentials import get_credential_store
                store = get_credential_store()
                ok = store.import_credentials(parsed["credentials_export"])
                summary["credentials_imported"] = ok
                # The providers whose logins this installation itself exported come back connected (a reinstall,
                # a restore): the provider settings in the file are never taken (see _NEVER_CROSSES_MACHINES).
                imported = list(getattr(store, "last_imported_providers", []) or [])
                if imported:
                    providers = list(config.get("sync_providers", []) or [])
                    connected = dict(config.get("providers_connected", {}) or {})
                    for pid in imported:
                        if pid not in providers:
                            providers.append(pid)
                        connected[pid] = True
                    config.set("sync_providers", providers)
                    config.set("providers_connected", connected)
                    config.save()
            except Exception as e:
                logger.warning(f"Credential import failed: {e}")
        else:
            summary["credentials_skipped_machine"] = True
            logger.info("Credentials skipped — different machine")

    return summary


def from_this_machine(parsed: dict) -> bool:
    """The file was written by this installation (an export of its own, restored after a reinstall, say)."""
    from core.machine import get_machine_id
    mid = str((parsed or {}).get("machine_id", "") or "")
    return bool(mid) and mid == (get_machine_id() or "")


def apply_import_chosen(parsed: dict, import_settings: bool, import_library: bool, import_credentials: bool,
                        merge_strategy: str = "keep_local") -> dict:
    """What a manual import does with the player's choices (Settings → Transfer, the question when a provider is
    connected): apply_import - except that the library of ANOTHER PC is taken in as the automatic sync takes it
    (core.config_sync.import_library). Being in a library is being installed on that computer: none of its titles
    is added here, the ones Not installed here have their cards brought up to date, the games both have get the
    details missing here (no path, program or provider record of this PC's is touched, whatever *merge_strategy*
    says), and differing values are marked on their cards. A file this installation wrote itself restores its own
    library, as before."""
    if not import_library or from_this_machine(parsed):
        return apply_import(parsed, import_settings, import_library, import_credentials, merge_strategy)
    save_config_snapshot("pre_import")
    summary = apply_import(parsed, import_settings, False, import_credentials, merge_strategy, _snapshot=False)
    from core import config_sync
    pre = config_sync.Preflight(kind="foreign", parsed=parsed, machine_name=str(parsed.get("machine_name", "") or ""))
    lib_summary = config_sync.import_library(pre, [], _snapshot=False)
    for key in ("games_added", "games_merged", "paths_cleared", "not_in_library", "cards_updated",
                "details_new", "details_changed"):
        if key in lib_summary:
            summary[key] = lib_summary[key]
    return summary


def _merge_game(existing: 'GameEntry', imported_dict: dict,
                strategy: str, machine_paths: bool = True) -> None:
    """Merge imported game data into an existing entry.

    User-valuable title info must never be silently dropped by an import:
    playtime fills only when local is zero (never inflate an existing total
    on re-import), last_played keeps the most recent timestamp (and carries
    its session length along), tags/name_history are unioned, and
    descriptive metadata fills fields that are empty locally.
    """
    # Playtime: transfer into an empty slot only. Taking max() on every
    # import could leave "ghost hours" when the same export is re-applied
    # or when both sides already reflect the same sessions.
    if existing.playtime_seconds <= 0:
        imported_playtime = int(imported_dict.get("playtime_seconds", 0) or 0)
        if imported_playtime > 0:
            existing.playtime_seconds = imported_playtime

    # last_played: keep the most recent; the matching session length
    # travels with whichever side wins.
    imported_last_played = imported_dict.get("last_played") or ""
    if imported_last_played and imported_last_played > (existing.last_played or ""):
        existing.last_played = imported_last_played
        imported_session = imported_dict.get("last_session_seconds", 0)
        if imported_session:
            existing.last_session_seconds = imported_session
    elif not existing.last_session_seconds:
        existing.last_session_seconds = imported_dict.get("last_session_seconds", 0)

    # Tags / name history: union, preserving existing order first
    for list_key in ("tags", "name_history"):
        imported_list = imported_dict.get(list_key) or []
        if imported_list:
            current = list(getattr(existing, list_key) or [])
            for v in imported_list:
                if v not in current:
                    current.append(v)
            setattr(existing, list_key, current)

    # Exe-path versions: union like tags/name_history, not gated by the
    # path strategy below — this is accumulating KNOWLEDGE (every install
    # either machine has ever seen this game running from), not a single
    # current-state fact the way exe_path/save_paths are. A local label
    # wins on a path both sides know, since it was derived the same way
    # either side would derive it.
    imported_versions = imported_dict.get("exe_path_versions") or {}
    if imported_versions and machine_paths:
        merged_versions = dict(existing.exe_path_versions or {})
        for path, label in imported_versions.items():
            merged_versions.setdefault(path, label)
        existing.exe_path_versions = merged_versions

    # Versions typed by hand, per program: union, the local one winning on a program both sides typed one for.
    imported_overrides = imported_dict.get("version_overrides") or {}
    if isinstance(imported_overrides, dict) and imported_overrides:
        merged_overrides = dict(existing.version_overrides or {})
        for path, version in imported_overrides.items():
            if isinstance(path, str) and isinstance(version, str) and version.strip():
                merged_overrides.setdefault(path, version.strip()[:80])
        existing.version_overrides = merged_overrides

    # Descriptive metadata: fill only fields that are empty locally
    for fill_key in ("description", "developer", "release_year",
                     "store_url", "category", "info_source", "engine"):
        if not getattr(existing, fill_key, "") and imported_dict.get(fill_key):
            setattr(existing, fill_key, imported_dict[fill_key])

    # Languages: union, like tags — what either machine's search found.
    imported_languages = imported_dict.get("languages") or []
    if imported_languages:
        from core.library import normalize_languages
        existing.languages = normalize_languages(
            list(existing.languages or []) + list(imported_languages))

    # Reviews: union keyed by source, local side winning. A review is written
    # once and is worth keeping — the same reasoning as playtime — but two
    # machines that both searched Steam hold the same verdict twice, so the
    # source is what decides identity. The user's own review ("user") stays
    # whatever this machine has: an import must not rewrite what they wrote.
    imported_reviews = imported_dict.get("reviews") or []
    if imported_reviews:
        from core.library import review_identity
        merged_reviews = list(existing.reviews or [])
        have = {review_identity(r) for r in merged_reviews if isinstance(r, dict)}
        for review in imported_reviews:
            if not isinstance(review, dict):
                continue
            key = review_identity(review)
            if not key or key in have:
                continue
            have.add(key)
            merged_reviews.append(review)
        existing.reviews = merged_reviews

    # Merge cloud metadata (copy to avoid in-place mutation before update_game)
    imported_cloud = imported_dict.get("cloud_metadata", {})
    if imported_cloud and machine_paths:
        merged = dict(existing.cloud_metadata)
        merged.update(imported_cloud)
        existing.cloud_metadata = merged
    elif imported_cloud:
        # What the other PC records about ITS providers and folders is about its own machine; the one thing
        # that is about the game is whom it absorbed, which tells this PC's sync which zips are the game's.
        theirs = [i for i in (imported_cloud.get("merged_from") or []) if i]
        if theirs:
            merged = dict(existing.cloud_metadata or {})
            merged["merged_from"] = list(dict.fromkeys(list(merged.get("merged_from") or []) + theirs))
            existing.cloud_metadata = merged

    # Merge per-game settings (not when keeping in step with another PC: how often THIS PC backs a game up is its own)
    for key in ("auto_backup_enabled", "backup_interval_sec"):
        if key in imported_dict and machine_paths:
            setattr(existing, key, imported_dict[key])

    # Path merge depends on strategy
    if strategy == "prefer_imported":
        existing.exe_path = imported_dict.get("exe_path", existing.exe_path)
        existing.save_paths = imported_dict.get("save_paths", existing.save_paths)
        existing.icon_path = imported_dict.get("icon_path", existing.icon_path)
        existing.save_paths_confirmed = False
    elif strategy == "merge":
        # Union of save paths
        imported_saves = imported_dict.get("save_paths", [])
        existing_set = set(existing.save_paths)
        for sp in imported_saves:
            if sp not in existing_set:
                existing.save_paths.append(sp)
        existing.save_paths_confirmed = False
    # "keep_local": don't touch paths


def _drop_foreign_paths(entry: 'GameEntry') -> None:
    """A game that comes in from another PC keeps only what exists on this one: the versions of its executable that are
    here, the unticked and chained save folders that survived _clear_invalid_paths, and none of the other PC's records
    about its providers (bar whom the game absorbed)."""
    entry.exe_path_versions = {p: lbl for p, lbl in (entry.exe_path_versions or {}).items() if p and Path(p).exists()}
    kept = set(entry.save_paths or [])
    entry.excluded_save_paths = [p for p in (entry.excluded_save_paths or []) if p in kept]
    entry.save_path_chains = {p: c for p, c in (entry.save_path_chains or {}).items() if p in kept}
    merged_from = [i for i in ((entry.cloud_metadata or {}).get("merged_from") or []) if i]
    entry.cloud_metadata = {"merged_from": merged_from} if merged_from else {}


def _drop_remote_paths(entry: 'GameEntry') -> bool:
    """Take every path on another computer (a UNC share, in any spelling: core.launch_trust.is_unc_path) off an
    entry that came in by import or sync - the program, its versions, the save folders. Nothing is asked of the
    disk to decide it. Such a path in the library is touched again and again (the card's icon, the process
    monitor's lookups, the folder watcher), and each touch signs in to that computer with the user's credentials:
    a file that puts one there needs no further click. A share kept on purpose is reached by a mapped drive letter.
    True when anything was dropped."""
    from core.launch_trust import is_unc_path
    dropped = False
    if entry.exe_path and is_unc_path(entry.exe_path):
        entry.exe_path = ""
        dropped = True
    for attr in ("save_paths", "excluded_save_paths"):
        paths = list(getattr(entry, attr, None) or [])
        kept = [p for p in paths if not is_unc_path(p)]
        if len(kept) != len(paths):
            setattr(entry, attr, kept)
            dropped = True
    versions = dict(entry.exe_path_versions or {})
    kept_v = {p: lbl for p, lbl in versions.items() if not is_unc_path(p)}
    if len(kept_v) != len(versions):
        entry.exe_path_versions = kept_v
        dropped = True
    if dropped:
        entry.save_paths_confirmed = False
        logger.warning(f"Import: paths on another computer (network shares) left out of {entry.name!r}")
    return dropped


def _clear_invalid_paths(entry: 'GameEntry') -> bool:
    """Clear paths that don't exist on this machine. Returns True if any were cleared.

    Virtual registry entries (registry:HKCU\\...) are ALWAYS kept: they are
    user-relative pointers whose key may simply not exist yet on this
    machine (it appears on first play or on restore) — dropping them here
    would permanently lose the registry-save wiring on config import.
    """
    from core.registry_saves import is_registry_path
    from core.launch_trust import is_unc_path
    cleared = False
    if entry.exe_path and (is_unc_path(entry.exe_path) or not Path(entry.exe_path).exists()):
        entry.exe_path = ""
        cleared = True
    valid_saves = [sp for sp in entry.save_paths
                   if is_registry_path(sp) or (not is_unc_path(sp) and Path(sp).exists())]
    if len(valid_saves) < len(entry.save_paths):
        cleared = True
    entry.save_paths = valid_saves
    if cleared:
        entry.save_paths_confirmed = False
    return cleared


# ── Config History ──────────────────────────────────────────────────────────

def save_config_snapshot(label: str = "") -> Optional[Path]:
    """Save current config + library to a timestamped snapshot folder."""
    try:
        CONFIG_HISTORY_DIR.mkdir(parents=True, exist_ok=True)
        # Use UTC for both folder name and metadata to avoid sort inconsistencies
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H-%M-%S")
        folder_name = f"{ts}_{label}" if label else ts
        snap_dir = CONFIG_HISTORY_DIR / folder_name
        snap_dir.mkdir(exist_ok=True)

        if CONFIG_FILE.exists():
            shutil.copy2(CONFIG_FILE, snap_dir / "config.json")
        if LIBRARY_FILE.exists():
            shutil.copy2(LIBRARY_FILE, snap_dir / "library.json")

        # Metadata
        meta = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "label": label,
            "machine_name": platform.node(),
        }
        (snap_dir / "metadata.json").write_text(
            json.dumps(meta, indent=2), encoding="utf-8"
        )

        # Enforce max history
        _enforce_history_limit()
        return snap_dir
    except Exception as e:
        logger.error(f"Could not save config snapshot: {e}")
        return None


def list_config_snapshots() -> list[dict]:
    """Return list of saved snapshots, newest first (no deletions)."""
    return _list_config_snapshots()


def prune_config_history() -> None:
    """Drop snapshots beyond ``MAX_CONFIG_HISTORY`` (e.g. after a limit change)."""
    _enforce_history_limit()


def _list_config_snapshots(history_dir: Path | None = None) -> list[dict]:
    root = Path(history_dir) if history_dir is not None else CONFIG_HISTORY_DIR
    if not root.exists():
        return []
    snapshots = []
    for d in root.iterdir():
        if not d.is_dir():
            continue
        meta_file = d / "metadata.json"
        meta = {}
        if meta_file.exists():
            try:
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
            except Exception:
                pass
        snapshots.append({
            "path": d,
            "timestamp": meta.get("timestamp", d.name[:19].replace("T", " ")),
            "label": meta.get("label", ""),
            "machine_name": meta.get("machine_name", ""),
        })
    snapshots.sort(key=lambda s: s["timestamp"], reverse=True)
    return snapshots


def _read_snapshot_payload(snapshot_path: Path) -> tuple[Optional[bytes], Optional[bytes]]:
    """Load config/library bytes from a snapshot folder into memory.

    Must run *before* any history mutation (``pre_restore`` / prune): with a
    full 5-slot history, creating a new snapshot can delete the oldest folder
    on disk — including the one being restored.
    """
    snapshot_path = Path(snapshot_path)
    src_config = snapshot_path / "config.json"
    src_library = snapshot_path / "library.json"
    config_bytes = src_config.read_bytes() if src_config.exists() else None
    library_bytes = src_library.read_bytes() if src_library.exists() else None
    return config_bytes, library_bytes


def restore_config_snapshot(snapshot_path: Path) -> bool:
    """Restore config + library from a snapshot. Saves current state first.

    Bytes are read into memory *before* ``pre_restore`` is written: with a
    history cap of five, creating that safety snapshot can delete the oldest
    folder — which may be the one the user just asked to restore.
    """
    try:
        config_bytes, library_bytes = _read_snapshot_payload(snapshot_path)
        if config_bytes is None and library_bytes is None:
            logger.error(f"Config restore: empty snapshot {snapshot_path}")
            return False

        # Safety net: snapshot current config before overwriting live files.
        save_config_snapshot("pre_restore")

        # What belongs to THIS machine survives the restore: the snapshot holds
        # the schedule stamps as they were when it was taken, and restoring it
        # wholesale sent every integrity/retention/update schedule back to that
        # moment — everything "due" again at once.
        from core.config_manager import get_config as _gc
        _keep = {k: v for k, v in _gc().get_all().items()
                 if k in _MACHINE_SPECIFIC_KEYS}

        # Same-dir tmp + replace: crash mid-write must not leave truncated
        # config/library (important on Unix where there is no AV retry path).
        from core import atomic_replace as _atomic_replace
        if config_bytes is not None:
            CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = CONFIG_FILE.with_suffix(".tmp")
            tmp.write_bytes(config_bytes)
            _atomic_replace(tmp, CONFIG_FILE)
        if library_bytes is not None:
            LIBRARY_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = LIBRARY_FILE.with_suffix(".tmp")
            tmp.write_bytes(library_bytes)
            _atomic_replace(tmp, LIBRARY_FILE)

        # Reload singletons.  Acquire their internal locks to avoid racing
        # with concurrent get()/set() calls from other threads.
        from core.config_manager import get_config
        from core.library import get_library
        cfg = get_config()
        with cfg._io_lock:
            cfg._load()
        for _k, _v in _keep.items():
            cfg.set(_k, _v)
        cfg.save()
        lib = get_library()
        with lib._lock:
            lib._load()

        # Notify the rest of the application that config/library changed
        # so all pages (library, sync, etc.) refresh their state.
        lib.library_loaded.emit()

        logger.info(f"Config restored from snapshot: {snapshot_path.name}")
        return True
    except Exception as e:
        logger.error(f"Config restore failed: {e}")
        return False


def self_check_config_history_restore() -> tuple[bool, str]:
    """In-app regression guard (no ``tests/`` folder required).

    Two parts:
    1. Health check of the REAL ``config_history`` checkpoints (read-only):
       every snapshot folder present on disk must be findable and readable —
       metadata parses, at least config/library payload exists and is valid
       JSON. Nothing is deleted or modified here.
    2. Sandbox restore test: builds an isolated history with a full slot
       count, reads the oldest snapshot the same way restore does, then
       deletes that folder (as prune would) and checks the in-memory payload
       is still the expected config. Never touches the user's real
       ``config_history`` or live config files.
    """
    import tempfile

    try:
        # ── Part 1: health of the real checkpoints ────────────────────────
        real_snaps = _list_config_snapshots()
        for s in real_snaps:
            p = s["path"]
            meta_file = p / "metadata.json"
            if not meta_file.exists():
                return False, f"checkpoint {p.name}: metadata.json missing"  # i18n-ignore (self-check diagnostic for bug reports)
            try:
                meta_file.read_text(encoding="utf-8")
            except Exception as e:
                return False, f"checkpoint {p.name}: metadata unreadable: {e}"
            config_file = p / "config.json"
            library_file = p / "library.json"
            if not config_file.exists() and not library_file.exists():
                return False, (
                    f"checkpoint {p.name}: neither config.json nor library.json"
                )
            for payload in (config_file, library_file):
                if not payload.exists():
                    continue
                try:
                    json.loads(payload.read_text(encoding="utf-8"))
                except Exception as e:
                    return False, f"checkpoint {p.name}: {payload.name} corrupt: {e}"

        # ── Part 2: sandbox restore vs full-slot rotation ──────────────────
        with tempfile.TemporaryDirectory(prefix="savesync_hist_check_") as td:
            root = Path(td)
            hist = root / "hist"
            hist.mkdir()
            oldest: Path | None = None
            for i in range(MAX_CONFIG_HISTORY):
                d = hist / f"2020-01-{i + 1:02d}T00-00-00"
                d.mkdir()
                (d / "config.json").write_text(
                    json.dumps({"snap": i}), encoding="utf-8")
                (d / "library.json").write_text("[]", encoding="utf-8")
                (d / "metadata.json").write_text(
                    json.dumps({"timestamp": f"2020-01-{i + 1:02d}T00:00:00"}),
                    encoding="utf-8",
                )
                if i == 0:
                    oldest = d
            assert oldest is not None
            config_bytes, library_bytes = _read_snapshot_payload(oldest)
            if not config_bytes:
                return False, "oldest snapshot config missing after read"  # i18n-ignore (self-check diagnostic for bug reports)
            # Simulate prune removing the folder that was just read.
            shutil.rmtree(oldest)
            if oldest.exists():
                return False, "sandbox oldest snapshot still on disk after prune"  # i18n-ignore (self-check diagnostic for bug reports)
            data = json.loads(config_bytes.decode("utf-8"))
            if data.get("snap") != 0:
                return False, f"payload snap={data.get('snap')!r}, expected 0"  # i18n-ignore (self-check diagnostic for bug reports)
            if library_bytes is None:
                return False, "oldest snapshot library missing after read"  # i18n-ignore (self-check diagnostic for bug reports)
            # Separate sandbox: enforce must drop extras beyond the cap.
            # Pass the dir explicitly — never rebind CONFIG_HISTORY_DIR (that
            # raced with live save_config_snapshot / auto-export).
            hist2 = root / "hist2"
            hist2.mkdir()
            for i in range(MAX_CONFIG_HISTORY + 1):
                d = hist2 / f"2020-03-{i + 1:02d}T00-00-00"
                d.mkdir()
                (d / "config.json").write_text(
                    json.dumps({"snap": i}), encoding="utf-8")
                (d / "library.json").write_text("[]", encoding="utf-8")
                (d / "metadata.json").write_text(
                    json.dumps({"timestamp": f"2020-03-{i + 1:02d}T00:00:00"}),
                    encoding="utf-8",
                )
            _enforce_history_limit(history_dir=hist2)
            left = [p for p in hist2.iterdir() if p.is_dir()]
            if len(left) > MAX_CONFIG_HISTORY:
                return False, (
                    f"history prune left {len(left)} dirs "  # i18n-ignore (self-check diagnostic for bug reports)
                    f"(max {MAX_CONFIG_HISTORY})"
                )
        return True, ""
    except Exception as e:
        logger.warning(f"Config history self-check failed: {e}")
        return False, str(e)[:200]


def _history_paths_match(a: Path, b: Path) -> bool:
    """True if *a* and *b* name the same directory (symlink-safe on Unix)."""
    try:
        if a.exists() and b.exists():
            return a.samefile(b)
    except OSError:
        pass
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return a == b


def delete_config_snapshot(
    snapshot_path: Path, *, history_dir: Path | None = None,
) -> bool:
    """Delete a snapshot folder under the active (or sandbox) history root."""
    try:
        snapshot_path = Path(snapshot_path)
        root = Path(history_dir) if history_dir is not None else CONFIG_HISTORY_DIR
        if snapshot_path.exists() and _history_paths_match(
            snapshot_path.parent, root,
        ):
            shutil.rmtree(snapshot_path)
            return True
    except Exception as e:
        logger.error(f"Could not delete snapshot: {e}")
    return False


def _enforce_history_limit(
    *, protect: Path | None = None, history_dir: Path | None = None,
):
    """Keep at most MAX_CONFIG_HISTORY snapshots.

    *protect* is never deleted (used if a caller still holds a path open).
    *history_dir* scopes list/delete (sandbox self-check); default is the
    real ``CONFIG_HISTORY_DIR``.
    """
    snaps = _list_config_snapshots(history_dir)
    protect_res = None
    if protect is not None:
        try:
            protect_res = Path(protect).resolve()
        except OSError:
            protect_res = Path(protect)

    def _resolved(p: Path) -> Path:
        try:
            return Path(p).resolve()
        except OSError:
            return Path(p)

    while len(snaps) > MAX_CONFIG_HISTORY:
        # Newest-first list: walk from the end for the oldest deletable entry.
        removed = False
        for idx in range(len(snaps) - 1, -1, -1):
            candidate = snaps[idx]
            if protect_res is not None and _resolved(candidate["path"]) == protect_res:
                continue
            if not delete_config_snapshot(
                candidate["path"], history_dir=history_dir,
            ):
                # Do not pretend the slot was freed — stop rather than
                # spinning on a path we cannot remove (perms / busy file).
                logger.warning(
                    "Config history prune could not delete %s",
                    candidate["path"],
                )
                return
            del snaps[idx]
            removed = True
            break
        if not removed:
            break


# ── Cloud Config Sync ───────────────────────────────────────────────────────

def upload_config_to_cloud(provider,
                           include_credentials: bool = True,
                           skip_if_unchanged: bool = False) -> bool | None:
    """Upload encrypted config to the connected sync provider.

    Returns True on success, False on error, None if skipped (unchanged).
    """
    try:
        encrypted = export_config(include_credentials,
                                  skip_if_unchanged=skip_if_unchanged)
        if encrypted is None:
            logger.info("Config upload skipped — no changes")
            return None
        encoded = base64.b64encode(encrypted)
        tmp = _unique_tmp("savesync_config_upload")
        try:
            tmp.write_bytes(encoded)
            from core.config_sync import cloud_config_path, note_pushed
            ok = provider.upload(tmp, cloud_config_path())
            if ok:
                note_pushed(provider)
            return ok
        finally:
            if tmp.exists():
                tmp.unlink()
    except Exception as e:
        logger.error(f"Cloud config upload failed: {e}")
        return False


def check_cloud_config(provider) -> Optional[dict]:
    """Check if a config file exists on the cloud provider.

    Returns {"exists": True, "remote_meta": RemoteFile} or None.
    Does NOT decrypt — just checks existence and metadata.
    """
    try:
        if not provider.is_connected:
            return None
        from core.config_sync import cloud_config_path
        meta = provider.get_remote_metadata(cloud_config_path())
        if meta is not None:
            return {"exists": True, "remote_meta": meta}
    except Exception as e:
        logger.debug(f"Cloud config check failed: {e}")
    return None


def download_and_parse_cloud_config(provider) -> dict:
    """Download config from cloud and decrypt it.

    Raises ValueError on corrupt data.
    """
    tmp = _unique_tmp("savesync_config_download")
    try:
        from core.config_sync import cloud_config_path
        ok = provider.download(cloud_config_path(), tmp)
        if not ok:
            raise RuntimeError("Download failed")
        encoded = tmp.read_bytes()
        encrypted = base64.b64decode(encoded)
        return import_config_from_bytes(encrypted)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _unique_tmp(stem: str) -> Path:
    """A temp file of its own: syncs of several games look at the configuration file at the same moment, and one
    deleting the file the other is reading made a good file look damaged."""
    import tempfile
    USER_DATA_DIR.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=stem + "_", suffix=".tmp", dir=str(USER_DATA_DIR))
    import os
    os.close(fd)
    return Path(name)


def remote_fingerprint(remote_meta) -> str:
    """Which version of the cloud file this is: its size and modification time (to the second, so providers
    that keep finer times do not look like a change)."""
    if remote_meta is None:
        return ""
    mod_str = ""
    if remote_meta.modified_at:
        mod_str = remote_meta.modified_at.replace(microsecond=0).isoformat()
    return f"{remote_meta.size_bytes}_{mod_str}"


def should_prompt_cloud_import(remote_meta) -> bool:
    """Determine if the user should be prompted to import cloud config.

    Returns False if: same machine, already imported, or user opted out.
    """
    from core.config_manager import get_config

    config = get_config()

    if config.get("suppress_cloud_config_prompt", False):
        return False

    # Build a stable fingerprint from remote metadata (see remote_fingerprint).
    if remote_meta is None:
        return False

    fingerprint = remote_fingerprint(remote_meta)
    last_hash = config.get("last_cloud_config_hash")
    if last_hash == fingerprint:
        return False  # already imported this version

    return True


def mark_cloud_config_imported(remote_meta) -> None:
    """Record that the cloud config was imported so we don't prompt again."""
    if remote_meta is None:
        return
    from core.config_manager import get_config
    config = get_config()
    fingerprint = remote_fingerprint(remote_meta)
    config.set("last_cloud_config_hash", fingerprint)
    config.set("last_cloud_config_import", datetime.now(timezone.utc).isoformat())
    config.save()


# ── Helpers ─────────────────────────────────────────────────────────────────

_INTERNAL_KEY = "SaveSync_ConfigTransfer_v2"


def _derive_transfer_key() -> bytes:
    """Derive the AES-256 key for config transfer from the internal fixed
    key (the v1 passphrase-based scheme is gone).

    This key is the same in every install — anyone reading this source can
    derive it too, so it is honest obfuscation for settings/library content
    (which embeds filesystem paths, e.g. the Windows username), NOT a
    confidentiality boundary. It is not a leak for the OAuth credentials a
    payload may carry, though: those are wrapped a second time, separately,
    under a per-machine key derived from machine_id + the OS-protected
    installation salt (see core.credentials.export_credentials /
    _export_key) — decrypting THIS layer only yields that still-encrypted
    blob, not usable tokens. Making this outer layer itself un-derivable
    would need a user-supplied passphrase, which the export format
    deliberately dropped for cross-machine, no-prompt portability.
    """
    return hashlib.sha256(
        _INTERNAL_KEY.encode()
    ).digest()
