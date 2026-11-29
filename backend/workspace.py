"""Serialized, crash-recoverable replacement of a family-tree workspace."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
import threading
import uuid
from typing import Iterator

from .db import assert_no_open_sqlite_connections
from .models import WorkspaceRecoveryError, WorkspaceSwapError

_JOURNAL_NAME = ".workspace-journal.json"
_LOCK_NAME = ".workspace.lock"
_TRANSACTION_PREFIX = ".workspace-txn-"
_TRANSACTION_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_thread_state = threading.local()
_registry_guard = threading.Lock()
_workspace_locks: dict[str, threading.RLock] = {}


def _lock_for(root: Path) -> threading.RLock:
    key = str(root.resolve())
    with _registry_guard:
        return _workspace_locks.setdefault(key, threading.RLock())


def _lock_depths() -> dict[str, int]:
    depths = getattr(_thread_state, "depths", None)
    if depths is None:
        depths = {}
        _thread_state.depths = depths
    return depths


def _acquire_process_lock(root: Path):
    lock_path = root / _LOCK_NAME
    handle = lock_path.open("a+b")
    handle.seek(0, os.SEEK_END)
    if handle.tell() == 0:
        handle.write(b"\0")
        handle.flush()
        os.fsync(handle.fileno())
    handle.seek(0)
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    except BaseException:
        handle.close()
        raise
    return handle


def _release_process_lock(handle) -> None:
    handle.seek(0)
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    handle.close()


@contextmanager
def workspace_operation(workspace_dir: str | Path) -> Iterator[None]:
    """Serialize service access across threads/processes and recover before use."""
    root = Path(workspace_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    key = str(root)
    local_lock = _lock_for(root)
    with local_lock:
        depths = _lock_depths()
        depth = depths.get(key, 0)
        process_handle = None
        if depth == 0:
            process_handle = _acquire_process_lock(root)
            try:
                _recover_workspace_locked(root)
            except BaseException:
                _release_process_lock(process_handle)
                raise
        depths[key] = depth + 1
        try:
            yield
        finally:
            if depth:
                depths[key] = depth
            else:
                depths.pop(key, None)
                if process_handle is not None:
                    _release_process_lock(process_handle)


def _fsync_directory(path: Path) -> None:
    if os.name == "nt":
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_json_durable(path: Path, value: dict[str, object]) -> None:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8")
    fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp_journal_")
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, path)
        _fsync_directory(path.parent)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise


def _copy_file_durable(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)
    with destination.open("r+b") as stream:
        os.fsync(stream.fileno())


def _copy_tree_durable(source: Path, destination: Path) -> None:
    if source.is_symlink() or not source.is_dir():
        raise OSError(f"Workspace media is not a regular directory: {source}")
    destination.mkdir(parents=True, exist_ok=True)
    paths = sorted(source.rglob("*"), key=lambda path: len(path.parts))
    for path in paths:
        if path.is_symlink():
            raise OSError(f"Workspace media contains a symbolic link: {path}")
        relative = path.relative_to(source)
        target = destination / relative
        if path.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        elif path.is_file():
            _copy_file_durable(path, target)
        else:
            raise OSError(f"Unsupported filesystem entry in workspace media: {path}")
    directories = [destination, *(destination / p.relative_to(source) for p in paths if p.is_dir())]
    for path in sorted(directories, key=lambda item: len(item.parts), reverse=True):
        _fsync_directory(path)


def _backup_sqlite(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    source_conn = sqlite3.connect(str(source), timeout=10.0)
    destination_conn = sqlite3.connect(str(destination), timeout=10.0)
    try:
        source_conn.backup(destination_conn)
        destination_conn.commit()
        integrity = destination_conn.execute("PRAGMA integrity_check;").fetchone()[0]
        fk_errors = destination_conn.execute("PRAGMA foreign_key_check;").fetchall()
        if integrity != "ok" or fk_errors:
            raise sqlite3.DatabaseError("SQLite backup did not pass integrity checks")
        checkpoint = source_conn.execute("PRAGMA wal_checkpoint(TRUNCATE);").fetchone()
        if checkpoint is not None:
            busy, log_frames, checkpointed_frames = map(int, checkpoint)
            if busy or (log_frames >= 0 and log_frames != checkpointed_frames):
                raise sqlite3.OperationalError("Active SQLite WAL could not be checkpointed")
    finally:
        destination_conn.close()
        source_conn.close()
    with destination.open("r+b") as stream:
        os.fsync(stream.fileno())


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _verify_workspace(
    root: Path,
    *,
    check_checksums: bool,
    require_meta: bool = True,
    check_meta: bool = True,
) -> None:
    db_path = root / "family.db"
    meta_path = root / "meta.json"
    if not db_path.is_file():
        raise WorkspaceRecoveryError("A workspace adatbázisa hiányzik.")
    if require_meta and not meta_path.is_file():
        raise WorkspaceRecoveryError("A workspace metaadata hiányzik.")

    conn = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=10.0)
    try:
        integrity = conn.execute("PRAGMA integrity_check;").fetchone()[0]
        fk_errors = conn.execute("PRAGMA foreign_key_check;").fetchall()
        if integrity != "ok" or fk_errors:
            raise WorkspaceRecoveryError("A workspace SQLite-adatbázisa nem integritáshelyes.")
        rows = conn.execute(
            "SELECT avatar_path FROM persons WHERE avatar_path != '';"
        ).fetchall()
    except sqlite3.DatabaseError as exc:
        raise WorkspaceRecoveryError("A workspace SQLite-adatbázisa nem nyitható meg.") from exc
    finally:
        conn.close()

    media_entry = root / "media"
    if media_entry.is_symlink() or (media_entry.exists() and not media_entry.is_dir()):
        raise WorkspaceRecoveryError("A workspace média mappája nem szabályos könyvtár.")
    media_root = media_entry.resolve()
    referenced_media: set[str] = set()
    for (avatar_path,) in rows:
        relative = str(avatar_path).lstrip("/")
        if "\\" in relative or not relative.startswith("media/"):
            raise WorkspaceRecoveryError("A workspace érvénytelen médiaútvonalat tartalmaz.")
        media_path = (root / relative).resolve()
        if not media_path.is_relative_to(media_root) or not media_path.is_file():
            raise WorkspaceRecoveryError("A workspace egy hivatkozott médiafájlja hiányzik.")
        referenced_media.add(relative)

    if not meta_path.is_file():
        return
    if not check_meta:
        return
    try:
        metadata = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise WorkspaceRecoveryError("A workspace metaadata nem olvasható.") from exc
    if not isinstance(metadata, dict):
        raise WorkspaceRecoveryError("A workspace metaadata hibás szerkezetű.")
    if not check_checksums:
        return

    checksums = metadata.get("checksums")
    if not isinstance(checksums, dict) or not checksums.get("family.db"):
        raise WorkspaceRecoveryError("Az aktív workspace adatbázis-checksumja hiányzik.")
    if not referenced_media.issubset(checksums):
        raise WorkspaceRecoveryError("Egy hivatkozott médiafájl checksumja hiányzik.")
    for relative, expected in checksums.items():
        if (
            not isinstance(relative, str)
            or not isinstance(expected, str)
            or relative.startswith("/")
            or "\\" in relative
            or ".." in Path(relative).parts
            or (relative != "family.db" and not relative.startswith("media/"))
        ):
            raise WorkspaceRecoveryError("A workspace checksum-listája érvénytelen.")
        target = (root / relative).resolve()
        if relative == "family.db":
            allowed_root = root.resolve()
        else:
            allowed_root = media_root
        if not target.is_relative_to(allowed_root) or not target.is_file():
            raise WorkspaceRecoveryError("A workspace egy checksum-fájlja hiányzik.")
        if _file_sha256(target).lower() != expected.strip().lower():
            raise WorkspaceRecoveryError("A workspace checksumja nem egyezik a fájl tartalmával.")


def _read_journal(root: Path) -> dict[str, object] | None:
    journal_path = root / _JOURNAL_NAME
    if not journal_path.exists():
        return None
    try:
        value = json.loads(journal_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise WorkspaceRecoveryError(
            "A workspace-csere journal sérült; a program nem nyitja meg a bizonytalan állapotú adatokat."
        ) from exc
    if (
        not isinstance(value, dict)
        or value.get("version") != 1
        or value.get("phase") not in {"prepared", "committed"}
        or not isinstance(value.get("transaction_id"), str)
        or not _TRANSACTION_ID_RE.fullmatch(value["transaction_id"])
    ):
        raise WorkspaceRecoveryError("A workspace-csere journal formátuma érvénytelen.")
    return value


def _transaction_root(root: Path, journal: dict[str, object]) -> Path:
    return root / f"{_TRANSACTION_PREFIX}{journal['transaction_id']}"


def _restore_old_workspace(root: Path, transaction: Path, journal: dict[str, object]) -> None:
    try:
        assert_no_open_sqlite_connections(root / "family.db")
    except sqlite3.OperationalError as exc:
        raise WorkspaceRecoveryError(
            "A workspace nem állítható vissza, amíg SQLite-kapcsolat használja az adatbázist."
        ) from exc

    old_dir = transaction / "old"
    flags = journal.get("old_present")
    names = ("family.db", "meta.json", "media")
    if not isinstance(flags, dict) or any(type(flags.get(name)) is not bool for name in names):
        raise WorkspaceRecoveryError("A workspace-csere journal régi állapotjelzői hiányoznak.")
    if not old_dir.is_dir():
        raise WorkspaceRecoveryError("A workspace helyreállítási mentése hiányzik.")

    for name in names:
        if not flags[name]:
            continue
        backup = old_dir / name
        expected_type = backup.is_dir() if name == "media" else backup.is_file()
        if backup.is_symlink() or not expected_type:
            raise WorkspaceRecoveryError(f"A workspace helyreállítási mentése hiányzik: {name}.")
    if flags["family.db"]:
        _verify_workspace(
            old_dir,
            check_checksums=False,
            require_meta=flags["meta.json"],
            check_meta=False,
        )

    for name in names:
        live = root / name
        backup = old_dir / name
        present = flags[name]
        if live.is_dir() and not live.is_symlink():
            shutil.rmtree(live)
        else:
            live.unlink(missing_ok=True)
        if not present:
            continue
        restore_path = root / f".restore-{journal['transaction_id']}-{name}"
        if restore_path.exists():
            if restore_path.is_dir() and not restore_path.is_symlink():
                shutil.rmtree(restore_path)
            else:
                restore_path.unlink()
        if name == "media":
            _copy_tree_durable(backup, restore_path)
        else:
            _copy_file_durable(backup, restore_path)
        os.replace(restore_path, live)
        _fsync_directory(root)

    if flags.get("family.db"):
        _verify_workspace(
            root,
            check_checksums=False,
            require_meta=bool(flags.get("meta.json")),
            check_meta=False,
        )


def _cleanup_transaction(root: Path, journal: dict[str, object]) -> None:
    transaction = _transaction_root(root, journal)
    (root / _JOURNAL_NAME).unlink(missing_ok=True)
    _fsync_directory(root)
    if transaction.exists():
        shutil.rmtree(transaction)
    _fsync_directory(root)


def _recover_workspace_locked(root: Path) -> None:
    journal = _read_journal(root)
    if journal is not None:
        transaction = _transaction_root(root, journal)
        if journal["phase"] == "committed":
            try:
                _verify_workspace(root, check_checksums=True)
            except (WorkspaceRecoveryError, OSError, sqlite3.Error):
                _restore_old_workspace(root, transaction, journal)
        else:
            _restore_old_workspace(root, transaction, journal)
        _cleanup_transaction(root, journal)

    legacy_backups = list(root.glob(".tmp_media_old_*"))
    if legacy_backups:
        raise WorkspaceRecoveryError(
            "Korábbi, journal nélküli média-backup található; a program a workspace-et nem nyitja meg automatikusan."
        )
    for candidate in root.glob(f"{_TRANSACTION_PREFIX}*"):
        if candidate.is_dir():
            shutil.rmtree(candidate)
        else:
            candidate.unlink()


def _install_path(source: Path, destination: Path, previous: Path) -> None:
    if destination.name == "family.db":
        os.replace(source, destination)
        _fsync_directory(destination.parent)
        return
    if destination.exists():
        previous.parent.mkdir(parents=True, exist_ok=True)
        os.replace(destination, previous)
    os.replace(source, destination)
    _fsync_directory(destination.parent)


def replace_workspace(workspace_dir: str | Path, prepared_workspace: str | Path) -> None:
    """Install a fully validated DB/meta/media generation with durable rollback."""
    root = Path(workspace_dir).resolve()
    prepared = Path(prepared_workspace).resolve()
    with workspace_operation(root):
        _verify_workspace(prepared, check_checksums=True)
        try:
            assert_no_open_sqlite_connections(root / "family.db")
        except sqlite3.OperationalError as exc:
            raise WorkspaceSwapError(
                "A workspace nem cserélhető, amíg egy SQLite-kapcsolat nyitva tartja az adatbázist."
            ) from exc

        transaction_id = uuid.uuid4().hex
        transaction = root / f"{_TRANSACTION_PREFIX}{transaction_id}"
        new_dir = transaction / "new"
        old_dir = transaction / "old"
        previous_dir = transaction / "previous-live"
        new_dir.mkdir(parents=True)
        old_dir.mkdir(parents=True)
        try:
            _copy_file_durable(prepared / "family.db", new_dir / "family.db")
            _copy_file_durable(prepared / "meta.json", new_dir / "meta.json")
            _copy_tree_durable(prepared / "media", new_dir / "media")
            _verify_workspace(new_dir, check_checksums=True)

            old_present = {
                name: (root / name).exists()
                for name in ("family.db", "meta.json", "media")
            }
            if old_present["family.db"]:
                _backup_sqlite(root / "family.db", old_dir / "family.db")
            if old_present["meta.json"]:
                _copy_file_durable(root / "meta.json", old_dir / "meta.json")
            if old_present["media"]:
                _copy_tree_durable(root / "media", old_dir / "media")

            for path in sorted(
                (item for item in transaction.rglob("*") if item.is_dir()),
                key=lambda item: len(item.parts),
                reverse=True,
            ):
                _fsync_directory(path)
            _fsync_directory(transaction)

            journal: dict[str, object] = {
                "version": 1,
                "transaction_id": transaction_id,
                "phase": "prepared",
                "old_present": old_present,
            }
            try:
                _write_json_durable(root / _JOURNAL_NAME, journal)
                for name in ("family.db", "media", "meta.json"):
                    _install_path(new_dir / name, root / name, previous_dir / name)
                _verify_workspace(root, check_checksums=True)
                journal["phase"] = "committed"
                _write_json_durable(root / _JOURNAL_NAME, journal)
            except BaseException as exc:
                active_changed = any(
                    (previous_dir / name).exists()
                    or not (new_dir / name).exists()
                    for name in ("family.db", "meta.json", "media")
                )
                if not active_changed:
                    _cleanup_transaction(root, journal)
                    raise WorkspaceSwapError(
                        "A workspace-csere biztonságosan elutasítva; az aktív workspace változatlan maradt."
                    ) from exc
                try:
                    _restore_old_workspace(root, transaction, journal)
                    _cleanup_transaction(root, journal)
                except BaseException as recovery_exc:
                    raise WorkspaceRecoveryError(
                        "A workspace-csere hibája után az automatikus visszaállítás sem volt ellenőrizhető; "
                        "a journal megmaradt, az alkalmazás nem használja a workspace-t."
                    ) from recovery_exc
                raise WorkspaceSwapError(
                    "A workspace-csere nem fejeződött be; az eredeti adatbázis, média és metaadat visszaállt."
                ) from exc

            try:
                _cleanup_transaction(root, journal)
            except OSError as exc:
                try:
                    _recover_workspace_locked(root)
                except BaseException as recovery_exc:
                    raise WorkspaceRecoveryError(
                        "Az új workspace elkészült, de a cserejournal/mentés takarítása sikertelen; "
                        "indításkor helyreállítás szükséges."
                    ) from recovery_exc
                raise WorkspaceSwapError(
                    "Az új workspace érvényes és aktív, de a csere utáni takarítás hibát jelzett."
                ) from exc
        except BaseException:
            if transaction.exists() and not (root / _JOURNAL_NAME).exists():
                shutil.rmtree(transaction)
            raise
