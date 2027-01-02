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
from typing import BinaryIO, Iterator

from .db import assert_no_open_sqlite_connections
from .models import WorkspaceRecoveryError, WorkspaceSwapError
from .workspace_state import TRASH_FILE, UNDO_FILE, read_state_file, write_state_file

_JOURNAL_NAME = ".workspace-journal.json"
_TRANSACTION_JOURNAL_NAME = "journal.json"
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


def _process_lock_handles() -> dict[str, BinaryIO]:
    handles = getattr(_thread_state, "process_lock_handles", None)
    if handles is None:
        handles = {}
        _thread_state.process_lock_handles = handles
    return handles


def _acquire_process_lock(root: Path) -> BinaryIO:
    lock_path = root / _LOCK_NAME
    handle = lock_path.open("a+b")
    try:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
            os.fsync(handle.fileno())
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    except BaseException as lock_error:
        try:
            handle.close()
        except BaseException as cleanup_error:
            lock_error.add_note(f"Workspace lock cleanup also failed: {cleanup_error!r}")
        raise
    return handle


def _release_process_lock(handle: BinaryIO) -> None:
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
        handles = _process_lock_handles()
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
            remaining = depths[key] - 1
            if remaining:
                depths[key] = remaining
                if process_handle is not None:
                    handles[key] = process_handle
            else:
                depths.pop(key, None)
                stored_handle = handles.pop(key, None)
                active_handle = process_handle if process_handle is not None else stored_handle
                if active_handle is not None:
                    _release_process_lock(active_handle)


def _fsync_directory(path: Path) -> None:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        create_file = kernel32.CreateFileW
        create_file.argtypes = (
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        )
        create_file.restype = wintypes.HANDLE
        flush_file_buffers = kernel32.FlushFileBuffers
        flush_file_buffers.argtypes = (wintypes.HANDLE,)
        flush_file_buffers.restype = wintypes.BOOL
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = (wintypes.HANDLE,)
        close_handle.restype = wintypes.BOOL

        handle = create_file(
            str(path),
            0x40000000,
            0x00000001 | 0x00000002 | 0x00000004,
            None,
            3,
            0x02000000,
            None,
        )
        if handle == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        flush_error: BaseException | None = None
        try:
            if not flush_file_buffers(handle):
                flush_error = ctypes.WinError(ctypes.get_last_error())
        except BaseException as exc:
            flush_error = exc
        if not close_handle(handle):
            close_error = ctypes.WinError(ctypes.get_last_error())
            if flush_error is not None:
                flush_error.add_note(f"Directory handle cleanup also failed: {close_error!r}")
            else:
                raise close_error
        if flush_error is not None:
            raise flush_error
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
    destination_conn: sqlite3.Connection | None = None
    operation_error: BaseException | None = None
    try:
        destination_conn = sqlite3.connect(str(destination), timeout=10.0)
        source_conn.backup(destination_conn)
        destination_conn.commit()
        integrity = destination_conn.execute("PRAGMA integrity_check;").fetchone()[0]
        fk_errors = destination_conn.execute("PRAGMA foreign_key_check;").fetchall()
        if integrity != "ok" or fk_errors:
            raise sqlite3.DatabaseError("SQLite backup did not pass integrity checks")
    except BaseException as exc:
        operation_error = exc
        raise
    finally:
        cleanup_error: BaseException | None = None
        for connection in (destination_conn, source_conn):
            if connection is None:
                continue
            try:
                connection.close()
            except BaseException as exc:
                if cleanup_error is None:
                    cleanup_error = exc
                else:
                    cleanup_error.add_note(f"Additional SQLite close failure: {exc!r}")
        if operation_error is not None and cleanup_error is not None:
            operation_error.add_note(f"SQLite backup cleanup also failed: {cleanup_error!r}")
        elif cleanup_error is not None:
            raise cleanup_error
    with destination.open("r+b") as stream:
        os.fsync(stream.fileno())


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _verify_workspace_sidecars(root: Path) -> None:
    documents: dict[str, dict[str, object]] = {}
    for kind, name in (("trash", TRASH_FILE), ("undo", UNDO_FILE)):
        path = root / name
        if path.is_symlink():
            raise WorkspaceRecoveryError(f"A workspace oldalfájlja szimbolikus hivatkozás: {name}.")
        if path.exists():
            documents[kind] = read_state_file(root, kind)
    if len(documents) == 2 and documents["trash"]["workspace_id"] != documents["undo"]["workspace_id"]:
        raise WorkspaceRecoveryError("A Lomtár és az Undo másik workspace-hez tartozik.")


def _verify_workspace(
    root: Path,
    *,
    check_checksums: bool,
    require_meta: bool = True,
    check_meta: bool = True,
) -> None:
    _verify_workspace_sidecars(root)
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
            or (
                relative not in {"family.db", TRASH_FILE, UNDO_FILE}
                and not relative.startswith("media/")
            )
        ):
            raise WorkspaceRecoveryError("A workspace checksum-listája érvénytelen.")
        target = (root / relative).resolve()
        if relative in {"family.db", TRASH_FILE, UNDO_FILE}:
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
    return _read_journal_file(journal_path)


def _read_journal_file(journal_path: Path) -> dict[str, object]:
    try:
        value = json.loads(journal_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkspaceRecoveryError(
            "A workspace-csere journal sérült; a program nem nyitja meg a bizonytalan állapotú adatokat."
        ) from exc
    phase = value.get("phase") if isinstance(value, dict) else None
    if (
        not isinstance(value, dict)
        or value.get("version") != 1
        or not isinstance(phase, str)
        or phase not in {"prepared", "committed"}
        or (
            "rollback_complete" in value
            and type(value["rollback_complete"]) is not bool
        )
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
        _assert_windows_sqlite_files_unlocked(root)
    except sqlite3.OperationalError as exc:
        raise WorkspaceRecoveryError(
            "A workspace nem állítható vissza, amíg SQLite-kapcsolat használja az adatbázist."
        ) from exc
    try:
        _checkpoint_workspace_wal(root)
    except sqlite3.Error as exc:
        raise WorkspaceRecoveryError(
            "A workspace nem állítható vissza, amíg a SQLite WAL/SHM fájljai használatban vannak."
        ) from exc

    old_dir = transaction / "old"
    flags = journal.get("old_present")
    names = ("family.db", "meta.json", "media", TRASH_FILE, UNDO_FILE)
    required_names = ("family.db", "meta.json", "media")
    if (
        not isinstance(flags, dict)
        or any(name not in flags or type(flags.get(name)) is not bool for name in required_names)
        or any(name in flags and type(flags.get(name)) is not bool for name in (TRASH_FILE, UNDO_FILE))
    ):
        raise WorkspaceRecoveryError("A workspace-csere journal régi állapotjelzői hiányoznak vagy érvénytelenek.")
    # Journals written before sidecar support may omit only the two sidecar flags.
    flags = {name: bool(flags.get(name, False)) for name in names}
    if not old_dir.is_dir():
        raise WorkspaceRecoveryError("A workspace helyreállítási mentése hiányzik.")

    # Validate any present backup sidecars before touching live files. Older
    # journals may legitimately have no sidecars.
    _verify_workspace_sidecars(old_dir)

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


def _transaction_changed_live_files(transaction: Path) -> bool:
    new_dir = transaction / "new"
    previous_dir = transaction / "previous-live"
    return any(
        (previous_dir / name).exists() or not (new_dir / name).exists()
        for name in ("family.db", "media", "meta.json", TRASH_FILE, UNDO_FILE)
    )


def _write_transaction_journal(transaction: Path, journal: dict[str, object]) -> None:
    _write_json_durable(transaction / _TRANSACTION_JOURNAL_NAME, journal)


def _checkpoint_workspace_wal(root: Path) -> None:
    """Checkpoint committed WAL data before replacing files or restoring a backup."""
    db_path = root / "family.db"
    sidecars = (root / "family.db-wal", root / "family.db-shm")
    if not db_path.is_file():
        if any(path.exists() for path in sidecars):
            raise sqlite3.OperationalError("SQLite sidecars exist without their database")
        return
    if not any(path.exists() for path in sidecars):
        return
    conn = sqlite3.connect(str(db_path), timeout=0.0)
    try:
        result = conn.execute("PRAGMA wal_checkpoint(TRUNCATE);").fetchone()
        if result is not None:
            busy, log_frames, checkpointed_frames = map(int, result)
            if busy or (log_frames >= 0 and log_frames != checkpointed_frames):
                raise sqlite3.OperationalError("SQLite sidecar files are still in use")
    finally:
        conn.close()
    if any(path.exists() for path in sidecars):
        raise sqlite3.OperationalError("SQLite sidecar files could not be released")


def _assert_windows_sqlite_files_unlocked(root: Path) -> None:
    if os.name != "nt":
        return

    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    create_file.restype = wintypes.HANDLE
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = (wintypes.HANDLE,)
    close_handle.restype = wintypes.BOOL
    invalid_handle = wintypes.HANDLE(-1).value

    for path in (
        root / "family.db-wal",
        root / "family.db-shm",
        root / "family.db",
    ):
        if not path.exists():
            continue
        handle = create_file(str(path), 0x80000000, 0, None, 3, 0x00000080, None)
        if handle == invalid_handle:
            raise sqlite3.OperationalError(
                f"SQLite file is still in use and cannot be replaced: {path}"
            )
        close_handle(handle)


def _recover_workspace_locked(root: Path) -> None:
    journal = _read_journal(root)
    if journal is None:
        manifests: list[dict[str, object]] = []
        for candidate in root.glob(f"{_TRANSACTION_PREFIX}*"):
            manifest = candidate / _TRANSACTION_JOURNAL_NAME
            if manifest.is_file():
                value = _read_journal_file(manifest)
                if candidate.name != f"{_TRANSACTION_PREFIX}{value['transaction_id']}":
                    raise WorkspaceRecoveryError("A workspace-csere journal útvonala érvénytelen.")
                manifests.append(value)
        if len(manifests) > 1:
            raise WorkspaceRecoveryError(
                "Több befejezetlen workspace-tranzakció található; automatikus helyreállítás nem biztonságos."
            )
        if manifests:
            journal = manifests[0]
    if journal is not None:
        transaction = _transaction_root(root, journal)
        transaction_journal_path = transaction / _TRANSACTION_JOURNAL_NAME
        if transaction_journal_path.is_file():
            transaction_journal = _read_journal_file(transaction_journal_path)
            if transaction_journal["transaction_id"] != journal["transaction_id"]:
                raise WorkspaceRecoveryError("A workspace-tranzakció journal azonosítója nem egyezik.")
            if (
                transaction_journal["phase"] == journal["phase"]
                and transaction_journal.get("rollback_complete")
            ):
                journal["rollback_complete"] = True
        if journal["phase"] == "committed":
            if not journal.get("rollback_complete"):
                try:
                    _verify_workspace(root, check_checksums=True)
                except (WorkspaceRecoveryError, OSError, sqlite3.Error):
                    _restore_old_workspace(root, transaction, journal)
                    journal["rollback_complete"] = True
                    _write_transaction_journal(transaction, journal)
                    _write_json_durable(root / _JOURNAL_NAME, journal)
        elif not journal.get("rollback_complete") and _transaction_changed_live_files(transaction):
            _restore_old_workspace(root, transaction, journal)
            journal["rollback_complete"] = True
            _write_transaction_journal(transaction, journal)
            _write_json_durable(root / _JOURNAL_NAME, journal)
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


def replace_workspace(
    workspace_dir: str | Path,
    prepared_workspace: str | Path,
    *,
    preserve_undo_generation: bool = False,
) -> dict[str, object]:
    """Install a validated workspace and return its installed metadata under lock."""
    root = Path(workspace_dir).resolve()
    prepared = Path(prepared_workspace).resolve()
    with workspace_operation(root):
        _verify_workspace(prepared, check_checksums=True)

        # A workspace replacement is itself a destructive boundary for
        # process-local Undo snapshots. Advance the staged generation beyond
        # both the live and imported values before installing any files. This
        # keeps stale snapshots in other service instances unusable even when
        # the imported workspace carries an older undo.json.
        staged_undo = read_state_file(prepared, "undo")
        live_undo_path = root / UNDO_FILE
        if live_undo_path.is_symlink():
            # Preserve the existing fail-closed behavior for unsafe sidecars.
            read_state_file(root, "undo")
        if live_undo_path.is_file():
            live_generation = read_state_file(root, "undo").get("undo_generation", 0)
        elif any(
            (root / name).exists()
            for name in ("family.db", "meta.json", TRASH_FILE, "media")
        ):
            # A non-empty workspace with a missing sidecar is corrupt, not fresh.
            read_state_file(root, "undo")
            raise WorkspaceRecoveryError("A workspace Undo oldalfájlja hiányzik.")
        else:
            live_generation = 0
        staged_generation = staged_undo.get("undo_generation", 0)
        target_generation = (
            max(live_generation, staged_generation)
            if preserve_undo_generation
            else max(live_generation, staged_generation) + 1
        )
        if target_generation != staged_generation:
            staged_undo = {
                **staged_undo,
                "revision": staged_undo["revision"] + 1,
                "undo_generation": target_generation,
            }
            write_state_file(
                prepared,
                "undo",
                staged_undo,
                expected_revision=staged_undo["revision"] - 1,
            )

        # The staged sidecar is covered by meta.json checksums. Refresh that
        # entry after advancing its generation so the normal verified swap
        # remains strict rather than bypassing checksum validation.
        metadata = json.loads((prepared / "meta.json").read_text(encoding="utf-8"))
        checksums = metadata.get("checksums")
        if not isinstance(checksums, dict):
            raise WorkspaceRecoveryError("A workspace checksum-listája érvénytelen.")
        checksums[UNDO_FILE] = _file_sha256(prepared / UNDO_FILE)
        _write_json_durable(prepared / "meta.json", metadata)

        try:
            assert_no_open_sqlite_connections(root / "family.db")
            _assert_windows_sqlite_files_unlocked(root)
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
            for name in (TRASH_FILE, UNDO_FILE):
                _copy_file_durable(prepared / name, new_dir / name)
            _verify_workspace(new_dir, check_checksums=True)

            old_present = {
                name: (root / name).exists()
                for name in ("family.db", "meta.json", "media", TRASH_FILE, UNDO_FILE)
            }
            try:
                _checkpoint_workspace_wal(root)
            except sqlite3.Error as exc:
                raise WorkspaceSwapError(
                    "A workspace nem cserélhető, amíg a SQLite WAL/SHM fájljai használatban vannak."
                ) from exc
            if old_present["family.db"]:
                _backup_sqlite(root / "family.db", old_dir / "family.db")
            if old_present["meta.json"]:
                _copy_file_durable(root / "meta.json", old_dir / "meta.json")
            if old_present["media"]:
                _copy_tree_durable(root / "media", old_dir / "media")
            for name in (TRASH_FILE, UNDO_FILE):
                if old_present[name]:
                    _copy_file_durable(root / name, old_dir / name)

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
            install_started = False
            try:
                _write_transaction_journal(transaction, journal)
                _write_json_durable(root / _JOURNAL_NAME, journal)
                for name in ("family.db", "media", "meta.json", TRASH_FILE, UNDO_FILE):
                    install_started = True
                    _install_path(new_dir / name, root / name, previous_dir / name)
                _verify_workspace(root, check_checksums=True)
                journal["phase"] = "committed"
                _write_transaction_journal(transaction, journal)
                _write_json_durable(root / _JOURNAL_NAME, journal)
            except BaseException as exc:
                active_changed = install_started and _transaction_changed_live_files(transaction)
                if not active_changed:
                    journal["rollback_complete"] = True
                    _write_transaction_journal(transaction, journal)
                    if (root / _JOURNAL_NAME).is_file():
                        _write_json_durable(root / _JOURNAL_NAME, journal)
                    _cleanup_transaction(root, journal)
                    raise WorkspaceSwapError(
                        "A workspace-csere biztonságosan elutasítva; az aktív workspace változatlan maradt."
                    ) from exc
                try:
                    _restore_old_workspace(root, transaction, journal)
                    journal["rollback_complete"] = True
                    _write_transaction_journal(transaction, journal)
                    _write_json_durable(root / _JOURNAL_NAME, journal)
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
                raise WorkspaceSwapError(
                    "Az új workspace érvényes és aktív, de a takarítás nem fejeződött be; "
                    "a helyreállítási journal és backup megmaradt.",
                    committed=True,
                ) from exc
        except BaseException:
            if (
                transaction.exists()
                and not (root / _JOURNAL_NAME).exists()
                and not (transaction / _TRANSACTION_JOURNAL_NAME).exists()
            ):
                shutil.rmtree(transaction)
            raise

        try:
            installed_metadata = json.loads((root / "meta.json").read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WorkspaceRecoveryError(
                "A telepített workspace metaadata nem olvasható vissza."
            ) from exc
        if not isinstance(installed_metadata, dict):
            raise WorkspaceRecoveryError("A telepített workspace metaadata hibás szerkezetű.")
        return installed_metadata
