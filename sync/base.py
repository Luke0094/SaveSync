"""
SaveSync - Base Sync Provider
Abstract interface all sync providers must implement.
"""
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

from i18n import t


_SECRET_FILE_MAGIC = b"SSENC1\n"


def write_secret_text(path, text: str) -> None:
    """Write a provider's token file (Google's token, MSAL's cache) encrypted, the way the credential store keeps
    logins - not as plain JSON readable by anything that copies the data folder (a backup, a roaming profile, a disk
    image). Restricted to the owner as before. Written beside, read back and compared before it replaces the file,
    so a failed encryption can never leave a token that cannot be read. Raises when there is no key: a token is not
    written in plain text instead."""
    import os
    from pathlib import Path
    from core.credentials import _derive_encryption_key, encrypt_data
    path = Path(path)
    blob = _SECRET_FILE_MAGIC + encrypt_data(text.encode("utf-8"), _derive_encryption_key())
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(blob)
    if _decode_secret(tmp.read_bytes()) != text:
        tmp.unlink(missing_ok=True)
        raise OSError(f"{path.name}: the encrypted copy did not read back the same - not replaced")
    os.replace(tmp, path)
    restrict_file_acl(path)


def _decode_secret(data: bytes) -> str:
    if data.startswith(_SECRET_FILE_MAGIC):
        from core.credentials import _derive_encryption_key, decrypt_data
        return decrypt_data(data[len(_SECRET_FILE_MAGIC):], _derive_encryption_key()).decode("utf-8")
    return data.decode("utf-8")


def read_secret_text(path) -> str:
    """A provider's token file as text - encrypted (write_secret_text) or, written by an older version, plain. A
    plain one is encrypted in place at once (best effort: left as it was when that cannot be done)."""
    from pathlib import Path
    path = Path(path)
    data = path.read_bytes()
    text = _decode_secret(data)
    if not data.startswith(_SECRET_FILE_MAGIC):
        try:
            write_secret_text(path, text)
            import logging
            logging.getLogger(__name__).info(f"{path.name}: plain-text token file encrypted")
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning(f"{path.name}: could not encrypt the plain-text token file: {e}")
    return text


def restrict_file_acl(path) -> None:
    """Restrict a credential/token file to the current user.

    Two mechanisms, one intent. os.open() with 0o600 has no effect on
    Windows, so the ACL is set with icacls; a chmod has no effect there
    either. Off Windows the chmod IS the answer, and returning early left
    a token written by a provider that did not pass its own mode at the
    umask — 0644 on a normal desktop.
    """
    import platform
    if platform.system() != "Windows":
        from core import restrict_to_owner
        restrict_to_owner(path)
        return
    try:
        import os
        import subprocess
        username = os.getenv("USERNAME", "")
        if not username:
            return
        # Remove inherited permissions and grant only the current user full
        # control. CREATE_NO_WINDOW is REQUIRED: SaveSync runs windowless
        # (console=False), so without it every icacls run — e.g. a token
        # refresh during the startup provider connect — flashes a console
        # window for an instant.
        from core import windows_system_exe
        subprocess.run(
            [windows_system_exe("icacls.exe"), str(path), "/inheritance:r",
             "/grant:r", f"{username}:(F)"],
            capture_output=True, timeout=10, check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as e:
        import logging
        logging.getLogger(__name__).debug(f"Could not restrict ACL on {path}: {e}")


# What BackupEntry.origin holds for a backup made on this machine (core.backup's default) - and also the id of the plain local-folder provider.
_OWN_BACKUPS_ORIGIN = "local"


def has_published_to(provider_id: str, entries) -> bool:
    """True when any of *entries* (BackupEntry rows) was uploaded to
    *provider_id* (``synced_to``) or downloaded from it (``origin``) — i.e. a
    shared index must exist there right now. One definition for everything that
    asks "has this game's history been through this provider?": the
    failed-fetch guard in sync_backups, and the launch-time lookup for a folder
    another machine renamed (SyncOrchestrator.find_renamed_remote_folder).
    A row that cannot be read counts as "no", never as a reason to fail.

    The ``origin`` half is not used for the plain local-folder provider, whose id is "local": that is ALSO the origin of every backup made on
    this machine, so for it an origin of "local" says nothing about having come through that folder - and read as if it did, the very first
    sync to it was refused ("could not confirm the shared backup index") for every game. There ``synced_to`` is the record: it is written when
    a backup goes up and it travels with the row in the index. (The cloud providers, and the OneDrive/Drive/Dropbox folder modes, have ids of
    their own and are untouched.)"""
    try:
        return any(
            provider_id in ((getattr(e, "cloud_metadata", None) or {}).get("synced_to") or [])
            or (provider_id != _OWN_BACKUPS_ORIGIN and getattr(e, "origin", "") == provider_id)
            for e in entries)
    except Exception:
        return False


@dataclass
class RemoteFile:
    """Metadata for a file stored on a remote provider."""
    path: str               # Remote path
    modified_at: datetime
    size_bytes: int
    checksum: Optional[str] = None
    machine_id: Optional[str] = None


@dataclass
class SyncResult:
    success: bool
    message: str = ""
    files_uploaded: int = 0
    files_downloaded: int = 0
    bytes_transferred: int = 0
    error: Optional[str] = None   # human-readable error string
    conflicts: Optional[list] = None        # backup_ids of the diverging remote backups
    # Newest timestamps on each side when a cross-machine divergence was
    # detected (ISO strings) — shown by the ConflictDialog.
    conflict_local_dt: str = ""
    conflict_remote_dt: str = ""
    # True when this run wrote the remote index.json — including a run that
    # moved no zip at all (a rename, a note, a changed row). Callers that
    # mirror the index elsewhere (the master index) key off this rather than
    # off the transfer counts, which stay 0 for exactly those runs.
    index_published: bool = False
    # {provider id: [backup ids]}: what the remote index held when this run was done with it. Kept per game by a
    # successful run (cloud_metadata["cloud_seen_ids"]): the next run asks about another machine's backups only
    # when they are NEW since then (see the divergence gate in sync_backups).
    seen_remote_ids: Optional[dict] = None

    def __post_init__(self):
        if self.conflicts is None:
            self.conflicts = []
        if self.seen_remote_ids is None:
            self.seen_remote_ids = {}


class SyncProvider(ABC):
    """Abstract base for all cloud/local sync providers."""

    PROVIDER_ID: str = "base"        # Override in subclass
    DISPLAY_NAME: str = "Base"       # Override in subclass (legacy, prefer DISPLAY_NAME_KEY)
    DISPLAY_NAME_KEY: str = ""       # i18n key for display name — evaluated at runtime

    def __init__(self, credentials: dict):
        self._credentials = credentials
        self._connected = False
        self._user_info: dict = {}
        # Short human-readable reason for the last connect() failure.
        # The settings UI shows this instead of a generic "authentication
        # failed" when connect() returns False without raising (e.g.
        # "rclone not found in PATH", "no URL provided").
        self.last_error: str = ""
        # Set by list_files() when it swallowed a REAL error and returned []
        # (None on success, and on the legitimate empty case of a missing
        # folder). Lets callers distinguish "confirmed empty" from "could
        # not verify" — the basis of _remote_folder_has_backup_zip's
        # fail-open. Every list_files implementation must reset it to None
        # on entry.
        self.last_list_error = None

    # ── Authentication ──────────────────────────────────────────────────────

    @abstractmethod
    def connect(self) -> bool:
        """Authenticate and establish connection. Return True on success."""

    @abstractmethod
    def disconnect(self):
        """Revoke tokens / clear credentials."""

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def user_display(self) -> str:
        return self._user_info.get("name") or self._user_info.get("email") or t("core.user_placeholder")

    # ── File operations ─────────────────────────────────────────────────────

    @abstractmethod
    def list_files(self, remote_folder: str) -> list[RemoteFile]:
        """List files in a remote folder."""

    @abstractmethod
    def upload(self, local_path: Path, remote_path: str) -> bool:
        """Upload a single file. Return True on success."""

    @abstractmethod
    def download(self, remote_path: str, local_path: Path) -> bool:
        """Download a single file. Return True on success."""

    @abstractmethod
    def delete_remote(self, remote_path: str) -> bool:
        """Delete a file from the remote. Return True on success."""

    @abstractmethod
    def remote_exists(self, remote_path: str) -> bool:
        """Check if a remote path exists."""

    @abstractmethod
    def get_remote_metadata(self, remote_path: str) -> Optional[RemoteFile]:
        """Get metadata for a single remote file."""

    # ── Backup-based sync ──────────────────────────────────────────────────

    def sync_backups(
        self,
        game_id: str,
        game_folder: str,
        backup_manager,
        direction: str = "auto",
        progress_callback=None,
        allow_fresh_index: bool = False,
    ) -> SyncResult:
        """Sync versioned backup ZIPs instead of raw save files.

        Remote structure:
            SaveSync/backup/{game_folder}/{backup_id}.zip
            SaveSync/backup/{game_folder}/index.json

        *direction*: "auto" = bidirectional, "up" = upload only, "down" = download only.

        *allow_fresh_index*: an index missing at *game_folder* is the expected
        state, not a failed fetch — the person was told that another machine
        renamed this game's remote folder and chose to keep the old name here,
        so this folder is being started over on purpose. Without it a game
        that has synced before refuses to create an index it cannot see.
        """
        import json as _json
        import logging as _logging
        _log = _logging.getLogger(__name__)

        remote_base = f"SaveSync/backup/{game_folder}"
        result = SyncResult(success=True)

        # ── 1. Gather local backup entries for this game ─────────────────
        local_entries = backup_manager.get_backups_for_game(game_id)
        local_ids = {e.backup_id for e in local_entries}
        remote_entries = []
        remote_ids = set()

        # ── 2. Download remote index.json (if exists) ────────────────────
        remote_index_path = f"{remote_base}/index.json"
        tmp_path = None
        index_seen = False
        try:
            if self.remote_exists(remote_index_path):
                import tempfile
                with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tmp:
                    tmp_path = Path(tmp.name)
                if self.download(remote_index_path, tmp_path):
                    try:
                        with open(tmp_path, encoding="utf-8") as f:
                            remote_entries = _json.load(f)
                        remote_ids = {e["backup_id"] for e in remote_entries}
                        index_seen = True
                    except Exception as e:
                        _log.warning(f"Could not parse remote index.json: {e}")
        except Exception as e:
            _log.warning(f"Could not fetch remote index: {e}")
        finally:
            if tmp_path:
                tmp_path.unlink(missing_ok=True)

        if not index_seen:
            # remote_exists()/download() can't tell "no index yet" apart
            # from "the check itself failed" (expired token, network blip,
            # rate limit) — every provider swallows that ambiguity to a
            # plain False/None. If THIS provider has previously published an
            # index for this game (an entry it uploaded — synced_to — or
            # downloaded — origin), a shared index must exist right now, so
            # an empty fetch is far more likely a failed check than a fresh
            # game — proceeding would upload an index built only from this
            # machine's entries and erase every other machine's history
            # from it. A raw foreign machine_id is NOT used for this check:
            # a P2P-received or hand-added orphan entry also carries a
            # foreign machine_id despite this provider never having touched
            # this game, which would make a genuinely first-ever sync here
            # permanently refuse to create an index at all.
            _has_synced_before = has_published_to(self.PROVIDER_ID, local_entries)
            if _has_synced_before and not allow_fresh_index:
                _log.warning(
                    f"sync_backups: remote index for {game_folder} came back "
                    f"empty but local history already knows of other machines — "
                    f"treating this as a failed fetch rather than risking the "
                    f"shared index"
                )
                result.success = False
                result.message = t("core.sync_index_unconfirmed")
                return result

        remote_at_start = set(remote_ids)

        # ── 2b. Cross-machine divergence gate (auto direction only) ───────
        # Both sides progressed independently: this machine has new backups
        # to upload AND the remote holds backups from ANOTHER machine that
        # are new since this machine last synced this game (and that it does
        # not have). Instead of silently merging the two histories, report a
        # conflict — the worker raises the ConflictDialog and the user's
        # choice re-runs the sync with an explicit direction (up / down /
        # both). "New since" is read off the ids the last successful sync saw
        # up there (cloud_metadata["cloud_seen_ids"], per provider): it used
        # to be a list of machines that had "confirmed" - which every upload
        # set to this machine itself, so after the first upload the question
        # was never asked again. pending_local_wins ("keep local") still opens it.
        if direction == "auto" and remote_entries:
            try:
                from core.machine import get_machine_id
                _my_mid = get_machine_id()
                _lib_entry = None
                try:
                    from core.library import get_library
                    _lib_entry = get_library().get_by_id(game_id)
                except Exception:
                    pass
                _meta = (_lib_entry.cloud_metadata or {}) if _lib_entry is not None else {}
                _seen = (_meta.get("cloud_seen_ids") or {}).get(self.PROVIDER_ID)
                if _seen is None:
                    # Never recorded (a sync made before this was kept): a game this machine already published
                    # was settled then - what is up there now is taken as seen. One it never published is asked
                    # about, as a first meeting always was.
                    _seen = (remote_ids if _my_mid in (_meta.get("download_confirmed_machines") or [])
                             else set())
                _seen = set(_seen)
                try:
                    _tomb = backup_manager.get_deleted_backup_ids(game_id)
                except Exception:
                    _tomb = set()
                _local_new = [
                    e for e in local_entries
                    if e.backup_id not in remote_ids
                    and not backup_manager.is_side_backup(e)
                ]
                _foreign_new = [
                    e for e in remote_entries
                    if e.get("backup_id") and e["backup_id"] not in local_ids
                    and e["backup_id"] not in _seen and e["backup_id"] not in _tomb
                    and e.get("machine_id") and e["machine_id"] != _my_mid
                ]
                if _local_new and _foreign_new:
                    _skip_gate = bool(_lib_entry is not None and _lib_entry.pending_local_wins)
                    if not _skip_gate:
                        result.conflicts = [e["backup_id"] for e in _foreign_new]
                        result.conflict_local_dt = max(
                            (e.created_at or "" for e in _local_new), default="")
                        result.conflict_remote_dt = max(
                            (e.get("created_at") or "" for e in _foreign_new), default="")
                        _log.info(
                            f"sync_backups: cross-machine divergence for {game_folder} "
                            f"({len(_foreign_new)} foreign backup(s)) — deferring to user"
                        )
                        return result
            except Exception as e:
                _log.debug(f"sync_backups: divergence gate skipped: {e}")

        uploaded_rows: dict = {}        # backup_id -> its row: what this run adds to the remote index
        refreshed_rows: dict = {}       # backup_id -> its row: this machine's rows it rewrites there (4b)

        # ── 3. Upload local-only backups ─────────────────────────────────
        # Pre-confirmation (temporary) backups stay local: they cover
        # auto-detected paths the user hasn't confirmed yet, so uploading
        # them would treat them as definitive. Once confirmed they get
        # promoted (flag cleared) and picked up by the next sync. A version
        # the user added by hand is deliberate, and goes up like any backup —
        # carrying its marker, so every machine keeps it beside the history.
        if direction in ("auto", "up"):
            to_upload = [
                e for e in local_entries
                if e.backup_id not in remote_ids
                and (not backup_manager.is_side_backup(e)
                     or backup_manager.is_manual_version(e))
            ]
            for entry in to_upload:
                zip_path = Path(entry.zip_path)
                if not zip_path.exists():
                    continue
                remote_zip = f"{remote_base}/{entry.backup_id}.zip"
                _log.info(f"Uploading backup {entry.backup_id} ({entry.size_human})")
                ok = self.upload(zip_path, remote_zip)
                if ok:
                    result.files_uploaded += 1
                    result.bytes_transferred += entry.size_bytes
                    # Track which provider this backup was synced to
                    # Must update the ORIGINAL entry in the index, not the copy
                    synced = entry.cloud_metadata.get("synced_to", [])
                    if self.PROVIDER_ID not in synced:
                        synced.append(self.PROVIDER_ID)
                        entry.cloud_metadata["synced_to"] = synced
                        backup_manager._mark_synced(entry.backup_id, self.PROVIDER_ID)
                    # Add to remote entries for the index update
                    _row = backup_manager.publishable_dict(entry)
                    remote_entries.append(_row)
                    remote_ids.add(entry.backup_id)
                    uploaded_rows[entry.backup_id] = _row
                else:
                    _log.error(f"Failed to upload backup {entry.backup_id}")
                    result.success = False
                if progress_callback:
                    progress_callback(result.files_uploaded, result.files_downloaded, result.bytes_transferred)

        # ── 4. Download remote-only backups ──────────────────────────────
        if direction in ("auto", "down"):
            # Never re-download a backup this machine deliberately deleted
            # (manual delete or local retention pruning). Without this, a
            # locally-pruned backup still listed in the remote index comes
            # straight back on every sync, gets pruned again, and every
            # session reports phantom uploads+downloads with unchanged data.
            tombstoned: set = set()
            try:
                tombstoned = backup_manager.get_deleted_backup_ids(game_id)
            except Exception:
                pass

            # Also skip entries that local retention would immediately
            # delete anyway (older than the merged local+remote window):
            # downloading them would be pure churn.
            doomed: set = set()
            try:
                from core.config_manager import get_config as _get_cfg
                from core.constants import (MAX_LOCAL_BACKUPS, BACKUP_RETENTION_DAYS,
                                            MIN_KEPT_BACKUPS)
                from core.backup import BackupEntry as _BE
                _cfg = _get_cfg()
                # The side branch stays out of this: it never goes up, so it
                # must not take places from the entries that do.
                merged: list = [e for e in local_entries
                                if not backup_manager.is_side_backup(e)]
                for rd in remote_entries:
                    bid = rd.get("backup_id")
                    if bid and bid not in local_ids:
                        try:
                            merged.append(_BE.from_dict(dict(rd)))
                        except Exception:
                            pass
                doomed = type(backup_manager).compute_deletions(
                    merged,
                    _cfg.get("max_local_backups", MAX_LOCAL_BACKUPS),
                    _cfg.get("backup_retention_days", BACKUP_RETENTION_DAYS),
                    _cfg.get("min_kept_backups", MIN_KEPT_BACKUPS),
                ) - local_ids
            except Exception as e:
                _log.debug(f"sync_backups: pre-download prune check failed: {e}")

            skipped = {e.get("backup_id") for e in remote_entries
                       if e.get("backup_id") in (tombstoned | doomed)
                       and e.get("backup_id") not in local_ids}
            if skipped:
                _log.info(
                    f"sync_backups: skipping {len(skipped)} remote backup(s) "
                    f"(locally deleted or beyond retention): {sorted(skipped)}"
                )

            from core.backup import is_safe_backup_id as _safe_bid
            _unsafe = [e.get("backup_id") for e in remote_entries
                       if e.get("backup_id") and not _safe_bid(e["backup_id"])]
            if _unsafe:
                # (every id becomes a path - here and on disk: one that is not a plain file name is never followed)
                _log.warning(f"sync_backups: ignoring {len(_unsafe)} remote row(s) whose backup id is not a safe "
                             f"file name: {_unsafe[:5]}")
            to_download = [e for e in remote_entries
                           if e.get("backup_id") and _safe_bid(e["backup_id"])
                           and e["backup_id"] not in local_ids
                           and e["backup_id"] not in tombstoned
                           and e["backup_id"] not in doomed]
            for rentry_dict in to_download:
                bid = rentry_dict["backup_id"]
                remote_zip = f"{remote_base}/{bid}.zip"
                _log.info(f"Downloading backup {bid}")
                tmp_dl = None
                try:
                    import tempfile
                    with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp:
                        tmp_dl = Path(tmp.name)
                    ok = self.download(remote_zip, tmp_dl)
                    if ok and tmp_dl.exists():
                        from core.backup import BackupEntry as _BE
                        # Set origin to this provider's ID
                        rentry_dict["origin"] = self.PROVIDER_ID
                        entry_obj = _BE.from_dict(rentry_dict)
                        # Strip local-only bookkeeping (last_restored above
                        # all — see BackupManager.strip_local_only_metadata)
                        # on the way IN too, not just publishable_dict on
                        # the way out: a row published before that
                        # stripping existed, or by an older build, must not
                        # get read back in here and mistaken for a fact
                        # about THIS machine's own restore history.
                        entry_obj.cloud_metadata = backup_manager.strip_local_only_metadata(
                            entry_obj.cloud_metadata)
                        # Re-stamp with the LOCAL game_id: a cross-PC backup
                        # carries the originating machine's random id, and
                        # get_backups_for_game(local_id) would never find it
                        # ("no backups found" after download). The backup_id
                        # keeps its original prefix — it's just an identifier.
                        entry_obj.game_id = game_id
                        zip_data = tmp_dl.read_bytes()
                        if backup_manager.import_backup(entry_obj, zip_data):
                            result.files_downloaded += 1
                            result.bytes_transferred += len(zip_data)
                        else:
                            result.success = False
                    else:
                        _log.error(f"Failed to download backup {bid}")
                        result.success = False
                except Exception as e:
                    _log.error(f"Error downloading backup {bid}: {e}")
                    result.success = False
                finally:
                    if tmp_dl and tmp_dl.exists():
                        tmp_dl.unlink(missing_ok=True)
                if progress_callback:
                    progress_callback(result.files_uploaded, result.files_downloaded, result.bytes_transferred)

        # ── 4b. Republish what this machine changed ABOUT a backup ────────
        # A backup's zip never changes, but what the index says about it
        # does: where an archive is read from, which of its folders are
        # switched on, a note, a rename. Those edits land on entries that
        # are already up there, so nothing is queued for upload, so the
        # index was never rewritten — and the provider kept the version
        # from the day the zip went up, however much had changed since.
        #
        # Only entries THIS machine made. The local copy is the authority
        # for its own rows; rewriting another machine's row out of a copy
        # that may be weeks stale is how two machines start overwriting
        # each other's index.
        metadata_changed = False
        if direction in ("auto", "up"):
            try:
                from core.machine import get_machine_id as _get_mid
                _me = _get_mid()
                _mine = {e.backup_id: e for e in local_entries
                         if e.machine_id == _me}
                for _i, _rd in enumerate(remote_entries):
                    _local = _mine.get(_rd.get("backup_id"))
                    if _local is None:
                        continue
                    _fresh = backup_manager.publishable_dict(_local)
                    if _fresh != _rd:
                        remote_entries[_i] = _fresh
                        refreshed_rows[_rd.get("backup_id")] = _fresh
                        metadata_changed = True
                if metadata_changed:
                    _log.info(
                        "sync_backups: republishing index for %s — metadata "
                        "changed since the zips went up", game_folder)
            except Exception as e:
                _log.debug(f"sync_backups: metadata refresh skipped: {e}")
        # ── 5. Upload updated remote index.json ──────────────────────────
        # Update the remote index when this run has something of its own to put
        # there (uploads, metadata edits) or was told to ("up"). A run that only
        # downloaded has nothing to add: rewriting the index then could only
        # erase a row another machine wrote in the meantime.
        if (uploaded_rows or refreshed_rows or result.files_uploaded > 0
                or metadata_changed or direction == "up"):
            # Made from the index as it is NOW, not the copy read at the start of this run (see publish_index): a
            # row another machine added meanwhile stays, one it removed stays removed, and what this run brings -
            # its new backups, its own rows rewritten - goes on top.
            def _with_mine(now: list) -> list:
                at = {r.get("backup_id"): i for i, r in enumerate(now)}
                for bid, row in refreshed_rows.items():
                    if bid in at:
                        now[at[bid]] = row
                for bid, row in uploaded_rows.items():
                    if bid not in at:
                        at[bid] = len(now)
                        now.append(row)
                return now
            try:
                written, rows, before_write, _confirmed = self.publish_index(
                    remote_index_path, remote_entries, _with_mine, must_have=set(uploaded_rows))
                if not written:
                    # A failure, not a warning: the remote index IS the
                    # record. Zips that went up without it are invisible to
                    # every other machine, and a run that reported success
                    # here would have this game written off as published
                    # — nothing would ever come back for it.
                    _log.error("Failed to upload updated remote index.json")
                    result.success = False
                else:
                    remote_entries = rows
                    remote_ids = {r.get("backup_id") for r in rows if r.get("backup_id")}
                    if (result.files_uploaded > 0 or result.files_downloaded > 0
                            or metadata_changed):
                        # Not for an explicit up/down that re-sent the same index:
                        # nothing new was published then.
                        result.index_published = True
                    # Another machine published backups of this game while this one was publishing its own: the
                    # two went on independently, which is the divergence the gate above asks about - found too
                    # late for the gate, so asked now (this machine's backups are up there already; the answer
                    # decides which save is played on from here).
                    if direction == "auto" and uploaded_rows:
                        from core.machine import get_machine_id as _gm
                        _me2 = _gm()
                        arrived = [r for r in before_write
                                   if r.get("backup_id") and r["backup_id"] not in remote_at_start
                                   and r["backup_id"] not in uploaded_rows
                                   and r.get("machine_id") and r["machine_id"] != _me2]
                        if arrived:
                            result.conflicts = [r["backup_id"] for r in arrived]
                            result.conflict_local_dt = max(
                                (str(r.get("created_at") or "") for r in uploaded_rows.values()), default="")
                            result.conflict_remote_dt = max(
                                (str(r.get("created_at") or "") for r in arrived), default="")
                            _log.info(f"sync_backups: {len(arrived)} backup(s) of another machine arrived for "
                                      f"{game_folder} while this one was publishing - asking")
            except Exception as e:
                _log.error(f"Could not update remote index: {e}")
                result.success = False

        # What this run SAW up there - what the gate above weighed - plus what it put there itself: kept by a
        # successful run (see the gate). Never a row that turned up later in the run (another machine writing
        # meanwhile): one this machine did not weigh stays unseen, and the next run's gate asks about it.
        result.seen_remote_ids = {self.PROVIDER_ID: sorted(b for b in (remote_at_start | set(uploaded_rows)) if b)}

        if result.success:
            # A sync has been here and published whatever needed publishing,
            # so the next sweep has no reason to come back for this one.
            # Cleared on a successful RUN rather than on an index upload:
            # plenty of changes need no upload at all — a local backup
            # pruned, a row that turned out to match — and a flag that only
            # an upload could clear would keep those games in every sweep
            # for good. An upload that was needed and FAILED takes success
            # down with it above, so the flag survives and the next sweep
            # comes back for it.
            try:
                backup_manager.clear_index_publish_flag(game_id)
            except Exception:
                _log.debug("could not clear the publish flag", exc_info=True)
            result.message = t("core.sync_complete")
        else:
            result.message = t("core.sync_files_failed")
        return result

    def list_cloud_backups(self, game_folder: str) -> list[dict]:
        """Fetch the remote backup index for a game. Returns list of entry dicts."""
        import json as _json
        import logging as _logging
        _log = _logging.getLogger(__name__)
        remote_index_path = f"SaveSync/backup/{game_folder}/index.json"
        tmp_path = None
        try:
            if not self.remote_exists(remote_index_path):
                return []
            import tempfile
            with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tmp:
                tmp_path = Path(tmp.name)
            if self.download(remote_index_path, tmp_path):
                try:
                    with open(tmp_path, encoding="utf-8") as f:
                        remote_entries = _json.load(f)
                    return remote_entries
                except Exception as e:
                    _log.warning(f"Could not parse remote index.json: {e}")
            return []
        except Exception as e:
            _log.warning(f"Could not fetch remote index: {e}")
            return []
        finally:
            if tmp_path:
                tmp_path.unlink(missing_ok=True)

    # ── The remote index, written by more than one machine ────────────────
    # index.json is one file that every machine rewrites whole, and no provider here offers a write that fails when
    # the file changed since it was read. Two machines finishing a session at the same moment both read it, both
    # add their row, both write - and the second write erased the first one's row (its zip stayed, invisible), with
    # neither asked anything. So a write is made from the index as it is just before writing, read back, and done
    # again while what this run put in (or took out) is not there.

    _INDEX_ATTEMPTS = 3

    def _read_index_rows(self, remote_index_path: str) -> Optional[list]:
        """The remote index's rows: [] when there is none, None when it could not be read."""
        import json as _json
        import tempfile
        tmp_path = None
        try:
            if not self.remote_exists(remote_index_path):
                return []
            with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tmp:
                tmp_path = Path(tmp.name)
            if not self.download(remote_index_path, tmp_path):
                return None
            with open(tmp_path, encoding="utf-8") as f:
                rows = _json.load(f)
            return rows if isinstance(rows, list) else None
        except Exception:
            return None
        finally:
            if tmp_path:
                tmp_path.unlink(missing_ok=True)

    def _upload_index_rows(self, remote_index_path: str, rows: list) -> bool:
        import json as _json
        import tempfile
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False, encoding="utf-8") as f:
            _json.dump(rows, f, indent=2)
            idx_tmp = Path(f.name)
        try:
            return bool(self.upload(idx_tmp, remote_index_path))
        finally:
            idx_tmp.unlink(missing_ok=True)

    def publish_index(self, remote_index_path: str, stale_rows: list, change,
                      must_have=(), must_not_have=()) -> tuple:
        """Rewrite the remote index as *change*(its rows as they are now) - *stale_rows*, what this run read at its
        start, standing in for an index that cannot be read now (a failed fetch must not become an index without
        the other machines' rows) - then read it back: while an id of *must_have* is missing from it, or one of
        *must_not_have* is in it, another machine wrote over this one, and the write is made again from what it
        wrote (a few times, a moment apart). An index that cannot be read back is taken as written.
        (written: bool, the rows the write was made from, the rows read just before that write, confirmed: bool)."""
        import logging as _logging
        import random
        import time
        _log = _logging.getLogger(__name__)
        want, unwanted = set(must_have), set(must_not_have)
        rows, base = list(stale_rows), list(stale_rows)
        for attempt in range(self._INDEX_ATTEMPTS):
            fresh = self._read_index_rows(remote_index_path)
            base = fresh if fresh is not None and (fresh or not stale_rows) else list(stale_rows)
            rows = change([dict(r) for r in base if isinstance(r, dict)])
            if not self._upload_index_rows(remote_index_path, rows):
                return False, rows, base, False
            back = self._read_index_rows(remote_index_path)
            if back is None:
                return True, rows, base, False
            ids = {r.get("backup_id") for r in back if isinstance(r, dict)}
            if want <= ids and not (unwanted & ids):
                return True, rows, base, True
            _log.info(f"publish_index: {remote_index_path} was written over by another machine meanwhile - "
                      f"writing it again (attempt {attempt + 2} of {self._INDEX_ATTEMPTS})")
            time.sleep(random.uniform(0.4, 1.6))
        _log.warning(f"publish_index: {remote_index_path} kept being written over; the next sync puts this "
                     f"machine's rows back")
        return True, rows, base, False

    def enforce_remote_limits(self, game_folder: str, remote_entries: list[dict],
        max_backups: int,
        retention_days: int,
        min_kept: int,
    ) -> list[dict]:
        """Delete remote backups that exceed limits. Returns the kept entries."""
        from core.backup import BackupEntry as _BE, BackupManager

        entry_objs = []
        for d in remote_entries:
            try:
                entry_objs.append(_BE.from_dict(d))
            except Exception:
                continue

        # Versions added by hand are a line of their own, as they are locally
        # (BackupManager._enforce_limits): one must not take a place from the
        # history it sits beside, or be the first thing age removes.
        history = [e for e in entry_objs if not BackupManager.is_manual_version(e)]
        added = [e for e in entry_objs if BackupManager.is_manual_version(e)]
        to_delete = (BackupManager.compute_deletions(history, max_backups, retention_days, min_kept)
                     | BackupManager.compute_deletions(added, max_backups, retention_days, min_kept))
        if not to_delete:
            return remote_entries

        remote_base = f"SaveSync/backup/{game_folder}"
        from core.backup import is_safe_backup_id as _safe_bid
        for bid in to_delete:
            if not _safe_bid(bid):
                continue        # (an id that is not a plain file name points elsewhere on the provider: never deleted)
            try:
                self.delete_remote(f"{remote_base}/{bid}.zip")
            except Exception:
                pass

        kept = [d for d in remote_entries if d.get("backup_id") not in to_delete]

        # Update remote index - from the index as it is now, not the copy this run read: a row another machine
        # added in the meantime is kept (see publish_index)
        try:
            _ok, rows, _base, _confirmed = self.publish_index(
                f"{remote_base}/index.json", kept,
                lambda now: [d for d in now if d.get("backup_id") not in to_delete],
                must_not_have=to_delete)
            if _ok:
                kept = rows
        except Exception:
            pass

        return kept

    # ── Credential schema ────────────────────────────────────────────────────

    @classmethod
    def credential_fields(cls) -> list[dict]:
        """
        Return UI field definitions for the settings dialog.
        Each dict: {id, label, type: text|password|file|oauth, required}
        """
        return []

    def validate_credentials(self, creds: dict) -> tuple[bool, str]:
        """Validate credentials before attempting connection. (ok, error_msg)"""
        return True, ""

    @staticmethod
    def _get_timeout(default=120):
        """The user's sync timeout from config — shared by every provider
        (rclone overrides this with a minimum-floor variant)."""
        try:
            from core.config_manager import get_config
            return get_config().get("sync_timeout", default)
        except Exception:
            return default

    def list_all_cloud_backups(self) -> dict[str, list[dict]]:
        """Fetch all cloud backups using the master index. Returns dict of {game_folder: entries}."""
        import json as _json

        tmp_path = None
        try:
            # Try to read the master index first
            master_index_path = "SaveSync/backup/index.json"
            if self.remote_exists(master_index_path):
                import tempfile
                with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tmp:
                    tmp_path = Path(tmp.name)
                if self.download(master_index_path, tmp_path):
                    with open(tmp_path, encoding="utf-8") as f:
                        master_data = _json.load(f)
                    return master_data.get("games", {})

            # Fallback: scan individual folders (for backward compatibility)
            return self._scan_all_folders_fallback()
        except Exception as e:
            import logging
            logger = logging.getLogger(__name__)
            logger.warning(f"Failed to list all cloud backups: {e}")
            return {}
        finally:
            if tmp_path:
                tmp_path.unlink(missing_ok=True)

    def _scan_all_folders_fallback(self) -> dict[str, list[dict]]:
        """Fallback method: scan all folders individually."""
        all_backups = {}
        try:
            backup_dir = "SaveSync/backup"
            if self.remote_exists(backup_dir):
                game_folders = self._list_remote_folders(backup_dir)
                for game_folder in game_folders:
                    entries = self.list_cloud_backups(game_folder)
                    if entries:
                        all_backups[game_folder] = entries
        except Exception:
            pass
        return all_backups

    def update_master_index(self, game_folder: str, entries: list[dict],
                            remove_folders: "list[str] | None" = None) -> bool:
        """Update the master index with backup info for a specific game.

        *remove_folders* names game folders that no longer exist on the
        provider (a renamed game's old one) and are dropped from the master
        index in the same write — see SyncWorker._migrate_remote_folders.
        *entries* None drops *game_folder* itself (its last backup was
        deleted) instead of setting it.

        Uses a **metadata-check** strategy to handle concurrent updates
        from other machines cheaply (no redundant download):

        1. Snapshot the remote file's metadata (mtime + size) — one
           lightweight API call, no download.
        2. Download and parse the current master index.
        3. Apply our update (set ``game_folder`` entries).
        4. Before uploading, re-check metadata.  If unchanged, no other
           machine wrote to the file — upload directly.
        5. If metadata **changed**, another machine wrote concurrently.
           Re-download the new version and **merge**: their game folders
           are preserved, ours wins for ``game_folder``.
        6. Upload the merged result.

        If the master index is corrupt or unparsable it is rebuilt from
        per-game remote indexes (best-effort).
        """
        import json as _json
        import logging as _logging
        _log = _logging.getLogger(__name__)

        tmp_files: list[Path] = []

        def _mktemp(suffix: str) -> Path:
            import tempfile
            f = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
            p = Path(f.name)
            f.close()
            tmp_files.append(p)
            return p

        def _meta_fingerprint(meta: "Optional[RemoteFile]") -> tuple:
            """Return a comparable fingerprint from RemoteFile metadata."""
            if meta is None:
                return (None, None, None)
            return (meta.modified_at, meta.size_bytes, meta.checksum)

        def _download_master() -> dict:
            """Download and parse the master index."""
            empty: dict = {"games": {}, "last_updated": ""}
            if not self.remote_exists(master_path):
                return empty
            tmp = _mktemp(".json")
            if not self.download(master_path, tmp):
                return empty
            try:
                with open(tmp, encoding="utf-8") as fh:
                    data = _json.load(fh)
                if not isinstance(data.get("games"), dict):
                    raise ValueError("missing or invalid 'games' key")
                return data
            except Exception as exc:
                _log.warning(f"Master index corrupt, will rebuild: {exc}")
                return self._rebuild_master_index()

        def _merge(base: dict, theirs: dict, ours_folder: str, ours_entries: list) -> dict:
            """Three-way merge: keep all of *theirs* game folders, override
            *ours_folder* with *ours_entries*."""
            merged_games = dict(theirs.get("games", {}))
            for gf, ents in base.get("games", {}).items():
                if gf not in merged_games:
                    merged_games[gf] = ents
            if ours_entries is None:
                merged_games.pop(ours_folder, None)
            else:
                merged_games[ours_folder] = ours_entries
            from datetime import timezone
            return {
                "games": merged_games,
                "last_updated": datetime.now(timezone.utc).isoformat(),
            }

        master_path = "SaveSync/backup/index.json"
        try:
            # Step 1: snapshot metadata before download (cheap API call)
            pre_meta = _meta_fingerprint(self.get_remote_metadata(master_path))

            # Step 2: download + parse
            base = _download_master()

            # Step 3: apply our update
            if entries is None:
                base.setdefault("games", {}).pop(game_folder, None)
            else:
                base.setdefault("games", {})[game_folder] = entries
            from datetime import timezone
            base["last_updated"] = datetime.now(timezone.utc).isoformat()

            def _drop_removed(data: dict) -> dict:
                for gone in (remove_folders or []):
                    if gone and gone != game_folder:
                        data.get("games", {}).pop(gone, None)
                return data

            _drop_removed(base)

            # Step 4: check if file changed since our download
            post_meta = _meta_fingerprint(self.get_remote_metadata(master_path))

            if pre_meta != post_meta:
                # Another machine wrote — re-download and merge. Dropped again
                # afterwards: their copy may still carry the folder we moved.
                _log.info("Master index changed during update, merging")
                theirs = _download_master()
                base = _drop_removed(_merge(base, theirs, game_folder, entries))

            # Step 5: upload
            ul_tmp = _mktemp(".json")
            with open(ul_tmp, "w", encoding="utf-8") as fh:
                _json.dump(base, fh, indent=2)
            return self.upload(ul_tmp, master_path)

        except Exception as exc:
            _log.warning(f"Failed to update master index: {exc}")
            return False
        finally:
            for p in tmp_files:
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass

    def _rebuild_master_index(self) -> dict:
        """Rebuild the master index from individual per-game remote indexes.

        Called as a recovery path when the master index is corrupt or
        unparsable.  Scans all game folders and assembles a fresh master
        index from their ``index.json`` files.
        """
        import logging as _logging
        _log = _logging.getLogger(__name__)
        _log.info("Rebuilding master index from per-game remote indexes")
        all_backups = self._scan_all_folders_fallback()
        from datetime import timezone
        return {
            "games": all_backups,
            "last_updated": datetime.now(timezone.utc).isoformat(),
        }

    def _list_remote_folders(self, remote_path: str) -> list[str]:
        """List folder names directly under remote_path, derived from list_files.

        Providers return RECURSIVE listings, as either full paths
        ("SaveSync/backup/<game>/<file>") or base-relative ones; the old
        exactly-two-segments rule matched neither shape, so homonym
        detection and the corrupt-index fallback scan silently returned []
        for every provider. A folder is any first component below
        remote_path that still has content beneath it.
        """
        try:
            base_parts = [p for p in remote_path.strip("/").split("/") if p]
            base_lower = [p.lower() for p in base_parts]
            folders: list[str] = []
            seen: set[str] = set()
            for file_info in self.list_files(remote_path):
                parts = [p for p in file_info.path.strip("/").split("/") if p]
                if base_lower and [p.lower() for p in parts[:len(base_lower)]] == base_lower:
                    rest = parts[len(base_parts):]
                else:
                    rest = parts   # provider returned base-relative paths
                if len(rest) >= 2:   # folder + at least one entry inside it
                    name = rest[0]
                    if name.lower() not in seen:
                        seen.add(name.lower())
                        folders.append(name)
            return folders
        except Exception:
            return []
