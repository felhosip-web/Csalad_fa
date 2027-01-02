"""Portable .ftree (ZIP) archive packager and unpackager."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

from . import __version__
from .db import CURRENT_SCHEMA_VERSION, connect_sqlite, ensure_schema
from .models import ConflictError, PackageError, TreeMeta, WorkspaceRecoveryError
from .repository import FamilyRepository
from .workspace_state import ensure_workspace_state_files, read_state_file
from .validators import utc_now_iso
from .workspace import replace_workspace

logger = logging.getLogger(__name__)

FORMAT_NAME = "ftree"
FORMAT_VERSION = 1
CHECKSUM_ALGORITHM = "sha256"
MAX_ARCHIVE_ENTRIES = 5000
MAX_ARCHIVE_UNCOMPRESSED_BYTES = 250 * 1024 * 1024  # 250 MB
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$", re.IGNORECASE)



def _trash_referenced_media(workspace_dir: Path) -> set[str]:
    """Return avatar files retained by recoverable tombstones in this workspace."""
    document = read_state_file(workspace_dir, "trash")
    referenced: set[str] = set()
    for item in document["items"]:
        if item.get("status") not in {"pending", "deleted", "restoring", "quarantined"}:
            continue
        payload = item.get("payload")
        person = payload.get("person") if isinstance(payload, dict) else None
        relative = person.get("avatar_path") if isinstance(person, dict) else None
        if not isinstance(relative, str):
            original = item.get("quarantine_original_entry")
            original_payload = original.get("payload") if isinstance(original, dict) else None
            original_person = (
                original_payload.get("person") if isinstance(original_payload, dict) else None
            )
            relative = original_person.get("avatar_path") if isinstance(original_person, dict) else None
        if isinstance(relative, str) and relative:
            normalized = relative.lstrip("/")
            parts = normalized.split("/")
            # Keep malformed non-empty references so export/finalization can
            # reject them before any filesystem access instead of omitting them.
            referenced.add(normalized)
    return referenced

def compute_sha256(file_path: Path) -> str:
    """Compute lowercase hexadecimal SHA-256 digest for a file."""
    digest = hashlib.sha256()
    with file_path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent), prefix=".tmp_", suffix=target.suffix or ".tmp"
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(str(tmp_path), str(target))
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def read_workspace_meta(workspace_dir: Path) -> TreeMeta:
    """Read meta.json from workspace, or synthesize defaults if missing."""
    meta_file = workspace_dir / "meta.json"
    now = utc_now_iso()
    data: dict[str, object] = {}
    if meta_file.is_file():
        try:
            loaded = json.loads(meta_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, json.JSONDecodeError):
            data = {}

    raw_checksums = data.get("checksums")
    checksums: dict[str, str] = {}
    if isinstance(raw_checksums, dict):
        for k, v in raw_checksums.items():
            if isinstance(k, str) and isinstance(v, str):
                checksums[k] = v

    return TreeMeta(
        format=str(data.get("format") or FORMAT_NAME),
        format_version=int(data.get("format_version") or FORMAT_VERSION),
        schema_version=int(data.get("schema_version") or CURRENT_SCHEMA_VERSION),
        tree_name=str(data.get("tree_name") or "Új családfa"),
        app_version=str(data.get("app_version") or __version__),
        created_at=str(data.get("created_at") or now),
        updated_at=str(data.get("updated_at") or now),
        person_count=int(data.get("person_count") or 0),
        union_count=int(data.get("union_count") or 0),
        relation_count=int(data.get("relation_count") or 0),
        checksum_algorithm=str(data.get("checksum_algorithm") or CHECKSUM_ALGORITHM),
        checksums=checksums,
    )


def write_workspace_meta(workspace_dir: Path, meta: TreeMeta) -> Path:
    meta_file = workspace_dir / "meta.json"
    _atomic_write_text(
        meta_file,
        json.dumps(meta.to_dict(), ensure_ascii=False, indent=2),
    )
    return meta_file


def initialize_workspace(workspace_dir: Path, *, tree_name: str = "Új családfa") -> Path:
    """Create or ensure a clean local workspace directory with family.db and media/."""
    workspace_dir.mkdir(parents=True, exist_ok=True)
    (workspace_dir / "media" / "avatars").mkdir(parents=True, exist_ok=True)
    db_path = workspace_dir / "family.db"
    conn = connect_sqlite(db_path)
    try:
        schema_ver = ensure_schema(conn)
        now = utc_now_iso()
        existing_name = conn.execute(
            "SELECT value FROM tree_settings WHERE key = 'tree_name';"
        ).fetchone()
        if existing_name is None:
            conn.execute(
                "INSERT INTO tree_settings (key, value, updated_at) VALUES ('tree_name', ?, ?);",
                (tree_name, now),
            )
            conn.commit()
            resolved_name = tree_name
        else:
            resolved_name = str(existing_name["value"])

        if not (workspace_dir / "meta.json").is_file():
            meta = TreeMeta(
                format=FORMAT_NAME,
                format_version=FORMAT_VERSION,
                schema_version=schema_ver,
                tree_name=resolved_name,
                app_version=__version__,
                created_at=now,
                updated_at=now,
                checksum_algorithm=CHECKSUM_ALGORITHM,
                checksums={},
            )
            write_workspace_meta(workspace_dir, meta)
    finally:
        conn.close()
    ensure_workspace_state_files(workspace_dir)
    return db_path


def _snapshot_sqlite(source_db: Path, dest_db: Path) -> None:
    """Use SQLite's online backup API to create a clean, single-file snapshot."""
    src_conn = connect_sqlite(source_db)
    dst_conn: sqlite3.Connection | None = None
    operation_error: BaseException | None = None
    try:
        dst_conn = sqlite3.connect(str(dest_db))
        src_conn.backup(dst_conn)
        dst_conn.commit()
    except BaseException as exc:
        operation_error = exc
        raise
    finally:
        cleanup_error: BaseException | None = None
        for connection in (dst_conn, src_conn):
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
            operation_error.add_note(f"SQLite snapshot cleanup also failed: {cleanup_error!r}")
        elif cleanup_error is not None:
            raise cleanup_error


def finalize_workspace(workspace_dir: Path) -> TreeMeta:
    """Validate a staged generation and write metadata checksums for its exact files."""
    db_path = workspace_dir / "family.db"
    if not db_path.is_file():
        raise PackageError("A staging workspace adatbázisa hiányzik.", code="MISSING_DATABASE")

    try:
        conn = connect_sqlite(db_path)
        try:
            integrity = conn.execute("PRAGMA integrity_check;").fetchone()[0]
            fk_errors = conn.execute("PRAGMA foreign_key_check;").fetchall()
            if integrity != "ok" or fk_errors:
                raise PackageError(
                    "A staging workspace adatbázisa nem integritáshelyes.",
                    code="CORRUPT_DATABASE",
                )
            try:
                FamilyRepository(conn).ensure_parent_child_graph_acyclic()
            except ConflictError as exc:
                raise PackageError(
                    "A staging workspace körkörös szülő–gyermek kapcsolatot tartalmaz.",
                    code="INVALID_PARENT_CHILD_CYCLE",
                ) from exc
            schema_version = ensure_schema(conn)
            person_count = int(conn.execute("SELECT COUNT(*) FROM persons;").fetchone()[0])
            union_count = int(conn.execute("SELECT COUNT(*) FROM unions;").fetchone()[0])
            relation_count = int(conn.execute("SELECT COUNT(*) FROM parent_child;").fetchone()[0])
            tree_name_row = conn.execute(
                "SELECT value FROM tree_settings WHERE key = 'tree_name';"
            ).fetchone()
            avatar_rows = conn.execute(
                "SELECT DISTINCT avatar_path FROM persons WHERE avatar_path != '';"
            ).fetchall()
            referenced_media = {str(row["avatar_path"]).lstrip("/") for row in avatar_rows}
        finally:
            conn.close()
        ensure_workspace_state_files(workspace_dir)
        referenced_media.update(_trash_referenced_media(workspace_dir))
        _snapshot_sqlite(db_path, workspace_dir / ".family-clean.db")
        clean_db = workspace_dir / ".family-clean.db"
        integrity_conn = sqlite3.connect(f"{clean_db.resolve().as_uri()}?mode=ro", uri=True)
        try:
            integrity = integrity_conn.execute("PRAGMA integrity_check;").fetchone()[0]
            fk_errors = integrity_conn.execute("PRAGMA foreign_key_check;").fetchall()
            if integrity != "ok" or fk_errors:
                raise PackageError(
                    "A staging workspace tiszta adatbázis-mentése nem integritáshelyes.",
                    code="CORRUPT_DATABASE",
                )
        finally:
            integrity_conn.close()
        os.replace(clean_db, db_path)
        for suffix in ("-wal", "-shm"):
            (workspace_dir / f"family.db{suffix}").unlink(missing_ok=True)

        media_entry = workspace_dir / "media"
        if media_entry.is_symlink() or (
            media_entry.exists() and not media_entry.is_dir()
        ):
            raise PackageError(
                "A staging workspace média mappája nem szabályos könyvtár.",
                code="INVALID_MEDIA_PATH",
            )
        media_root = media_entry.resolve()
        if media_root.is_dir():
            for candidate in media_root.rglob("*"):
                if candidate.is_symlink():
                    raise PackageError(
                        "A staging workspace média mappája nem tartalmazhat szimbolikus linket.",
                        code="INVALID_MEDIA_PATH",
                    )
                if candidate.is_file():
                    relative = candidate.relative_to(workspace_dir.resolve()).as_posix()
                    if relative not in referenced_media:
                        candidate.unlink()
        ensure_workspace_state_files(workspace_dir)
        checksums = {
            "family.db": compute_sha256(db_path),
            "trash.json": compute_sha256(workspace_dir / "trash.json"),
            "undo.json": compute_sha256(workspace_dir / "undo.json"),
        }
        for relative in sorted(referenced_media):
            candidate = (workspace_dir / relative).resolve()
            if (
                "\\" in relative
                or not relative.startswith("media/")
                or not candidate.is_relative_to(media_root)
                or not candidate.is_file()
            ):
                raise PackageError(
                    "A staging workspace egy hivatkozott médiafájlja hiányzik vagy érvénytelen.",
                    code="MISSING_MEDIA",
                )
            checksums[relative] = compute_sha256(candidate)

        meta = read_workspace_meta(workspace_dir)
        now = utc_now_iso()
        meta.schema_version = schema_version
        meta.tree_name = str(tree_name_row["value"]) if tree_name_row else meta.tree_name
        meta.person_count = person_count
        meta.union_count = union_count
        meta.relation_count = relation_count
        meta.updated_at = now
        meta.checksum_algorithm = CHECKSUM_ALGORITHM
        meta.checksums = checksums
        write_workspace_meta(workspace_dir, meta)
        return meta
    except PackageError:
        raise
    except (OSError, sqlite3.Error) as exc:
        logger.exception("Failed to finalize staged workspace")
        raise PackageError(
            "Nem sikerült ellenőrizni és előkészíteni a workspace-et.",
            code="WORKSPACE_STAGING_ERROR",
        ) from exc


def export_ftree_package(workspace_dir: Path, output_path: Path) -> Path:
    """Bundle family.db, referenced media/, and meta.json (with SHA-256 checksums) atomically."""
    db_path = workspace_dir / "family.db"
    if not db_path.is_file():
        raise PackageError(
            "Nincs aktív családfa adatbázis a mentéshez.",
            code="PACKAGE_NO_DATABASE",
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        with tempfile.TemporaryDirectory(prefix="ftree_export_") as tmp_dir_str:
            tmp_dir = Path(tmp_dir_str)
            snapshot_db = tmp_dir / "family.db"
            _snapshot_sqlite(db_path, snapshot_db)

            conn = connect_sqlite(snapshot_db)
            try:
                schema_ver = ensure_schema(conn)
                person_count = int(conn.execute("SELECT COUNT(*) FROM persons;").fetchone()[0])
                union_count = int(conn.execute("SELECT COUNT(*) FROM unions;").fetchone()[0])
                relation_count = int(conn.execute("SELECT COUNT(*) FROM parent_child;").fetchone()[0])
                name_row = conn.execute(
                    "SELECT value FROM tree_settings WHERE key = 'tree_name';"
                ).fetchone()
                avatar_rows = conn.execute(
                    "SELECT DISTINCT avatar_path FROM persons WHERE avatar_path != '';"
                ).fetchall()
                referenced_media = {str(r["avatar_path"]).lstrip("/") for r in avatar_rows}
            finally:
                conn.close()

            ensure_workspace_state_files(workspace_dir)
            tombstone_media = _trash_referenced_media(workspace_dir)
            referenced_media.update(tombstone_media)
            sidecar_files: list[tuple[str, Path]] = [(name, workspace_dir / name) for name in ("trash.json", "undo.json")]
            media_files: list[tuple[str, Path]] = []
            checksums: dict[str, str] = {
                "family.db": compute_sha256(snapshot_db),
                **{name: compute_sha256(path) for name, path in sidecar_files},
            }

            media_root = (workspace_dir / "media").resolve()
            # Tombstone portraits are mandatory backup content even when the
            # entire media directory has disappeared. Validate them before
            # touching/replacing the destination archive.
            for rel in sorted(tombstone_media):
                candidate = (workspace_dir / rel).resolve()
                if (
                    "\\" in rel
                    or not rel.startswith("media/")
                    or not candidate.is_relative_to(media_root)
                    or not candidate.is_file()
                ):
                    raise PackageError(
                        "A Lomtárban megőrzött portrékép hiányzik a munkaterületről.",
                        code="MISSING_TOMBSTONE_MEDIA",
                    )
            if media_root.is_dir():
                for rel in sorted(referenced_media):
                    if "\\" in rel or not rel.startswith("media/"):
                        continue
                    candidate = (workspace_dir / rel).resolve()
                    if candidate.is_file() and candidate.is_relative_to(media_root):
                        checksums[rel] = compute_sha256(candidate)
                        media_files.append((rel, candidate))
                    elif rel in tombstone_media:
                        raise PackageError(
                            "A Lomtárban megőrzött portrékép hiányzik a munkaterületről.",
                            code="MISSING_TOMBSTONE_MEDIA",
                        )

            prev_meta = read_workspace_meta(workspace_dir)
            now = utc_now_iso()
            meta = TreeMeta(
                format=FORMAT_NAME,
                format_version=FORMAT_VERSION,
                schema_version=schema_ver,
                tree_name=str(name_row["value"]) if name_row else prev_meta.tree_name,
                app_version=__version__,
                created_at=prev_meta.created_at or now,
                updated_at=now,
                person_count=person_count,
                union_count=union_count,
                relation_count=relation_count,
                checksum_algorithm=CHECKSUM_ALGORITHM,
                checksums=checksums,
            )
            write_workspace_meta(workspace_dir, meta)

            # Create temp archive in the exact same directory as output_path for true atomic os.replace
            fd, tmp_zip_name = tempfile.mkstemp(
                dir=str(output_path.parent), prefix=".tmp_export_", suffix=".ftree"
            )
            os.close(fd)
            tmp_zip = Path(tmp_zip_name)
            try:
                with zipfile.ZipFile(
                    tmp_zip, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=6
                ) as zf:
                    zf.writestr("meta.json", json.dumps(meta.to_dict(), ensure_ascii=False, indent=2))
                    zf.write(snapshot_db, arcname="family.db")
                    for name, candidate in sidecar_files:
                        zf.write(candidate, arcname=name)
                    for rel, candidate in media_files:
                        zf.write(candidate, arcname=rel)

                with tmp_zip.open("r+b") as fh:
                    os.fsync(fh.fileno())
                os.replace(str(tmp_zip), str(output_path))
            except Exception:
                if tmp_zip.exists():
                    tmp_zip.unlink(missing_ok=True)
                raise
    except PackageError:
        raise
    except (OSError, sqlite3.Error, zipfile.BadZipFile) as exc:
        logger.exception("Package export failed")
        raise PackageError(
            "Nem sikerült elkészíteni a .ftree mentési fájlt.",
            code="PACKAGE_EXPORT_ERROR",
            hint="Ellenőrizd a rendelkezésre álló tárhelyet, majd próbáld meg újra.",
        ) from exc
    return output_path


def _validate_zip_member(info: zipfile.ZipInfo, target_root: Path) -> Path:
    """Prevent Zip Slip path traversal and unsafe archive entries."""
    raw_name = info.filename
    if not raw_name or raw_name.startswith("/") or "\\" in raw_name:
        raise PackageError(
            "A csomag érvénytelen fájlelérési utat tartalmaz.",
            code="INVALID_ARCHIVE_ENTRY",
        )

    posix = PurePosixPath(raw_name)
    if posix.is_absolute() or ".." in posix.parts:
        raise PackageError(
            "A csomag nem engedélyezett elérési utat tartalmaz.",
            code="INVALID_ARCHIVE_ENTRY",
        )

    resolved_root = target_root.resolve()
    dest = (resolved_root / Path(*posix.parts)).resolve()
    if not dest.is_relative_to(resolved_root):
        raise PackageError(
            "A csomag nem engedélyezett célútvonalat tartalmaz.",
            code="INVALID_ARCHIVE_ENTRY",
        )
    return dest


def _verify_staged_checksums(staging: Path, raw_meta: dict[str, object] | None) -> tuple[bool, str | None]:
    """Verify SHA-256 checksums in staged meta.json.

    Returns (checksums_enforced, legacy_warning).
    """
    if raw_meta is None or "checksums" not in raw_meta or raw_meta.get("checksums") is None:
        return (
            False,
            "Ez egy régebbi .ftree csomag, amely még nem tartalmaz SHA-256 ellenőrzőösszeget. A következő mentéskor már automatikusan védve lesz.",
        )

    algo = str(raw_meta.get("checksum_algorithm") or CHECKSUM_ALGORITHM).strip().lower()
    if algo != CHECKSUM_ALGORITHM:
        raise PackageError(
            "A csomag ismeretlen ellenőrzőösszeg-algoritmust használ, ezért nem tölthető be biztonságosan.",
            code="CHECKSUM_MISMATCH",
            hint="Ellenőrizd, hogy valóban a Családfa alkalmazással mentett .ftree fájlt választottál-e ki.",
        )

    raw_checksums = raw_meta.get("checksums")
    if not isinstance(raw_checksums, dict) or "family.db" not in raw_checksums:
        raise PackageError(
            "A csomag ellenőrzőösszeg-adatai hiányosak vagy sérültek.",
            code="CHECKSUM_MISMATCH",
            hint="A fájl sérült vagy módosult. Próbálj meg egy korábbi ép biztonsági mentést betölteni.",
        )

    staging_root = staging.resolve()
    for rel_key, expected_val in raw_checksums.items():
        if (
            not isinstance(rel_key, str)
            or not isinstance(expected_val, str)
            or not rel_key
            or rel_key.startswith("/")
            or "\\" in rel_key
            or ".." in PurePosixPath(rel_key).parts
            or (
                rel_key not in {"family.db", "trash.json", "undo.json"}
                and not rel_key.startswith("media/")
            )
        ):
            raise PackageError(
                "A csomag ellenőrzőösszeg-listája érvénytelen hivatkozást tartalmaz.",
                code="CHECKSUM_MISMATCH",
            )

        if not _SHA256_HEX_RE.match(expected_val.strip()):
            raise PackageError(
                "A csomagban található SHA-256 ellenőrzőösszeg formátuma hibás.",
                code="CHECKSUM_MISMATCH",
            )

        target = (staging_root / rel_key).resolve()
        if not target.is_relative_to(staging_root) or not target.is_file():
            raise PackageError(
                "A csomagból hiányzik egy ellenőrzőösszeggel védett fájl, ezért a betöltés megszakadt.",
                code="CHECKSUM_MISMATCH",
                hint="A .ftree archívum hiányos vagy megsérült. Használj egy korábbi biztonsági mentést.",
            )

        actual_hex = compute_sha256(target)
        if not hmac.compare_digest(actual_hex.lower(), expected_val.strip().lower()):
            raise PackageError(
                "A családfa csomag ellenőrzőösszege (SHA-256) nem egyezik: a fájl megsérült vagy módosult.",
                code="CHECKSUM_MISMATCH",
                hint="A sérült adatok betöltése a családfád védelme érdekében megszakadt. Próbáld meg egy korábbi mentésből visszaállítani.",
            )

    return True, None


def import_ftree_package_checked(
    archive_path: Path, workspace_dir: Path
) -> tuple[TreeMeta, str | None]:
    """Validate checksums, SQLite integrity, and unpack a .ftree ZIP archive atomically."""
    if not archive_path.is_file():
        raise PackageError(
            "A megadott .ftree csomagfájl nem található.",
            code="PACKAGE_NOT_FOUND",
        )

    if not zipfile.is_zipfile(archive_path):
        raise PackageError(
            "A kiválasztott fájl nem érvényes .ftree csomag.",
            code="INVALID_ARCHIVE",
            hint="Ellenőrizd, hogy valóban egy .ftree kiterjesztésű családfa mentést választottál-e ki.",
        )

    with tempfile.TemporaryDirectory(prefix="ftree_import_") as tmp_dir_str:
        staging = Path(tmp_dir_str)
        total_uncompressed = 0

        try:
            with zipfile.ZipFile(archive_path, mode="r") as zf:
                infos = zf.infolist()
                if len(infos) > MAX_ARCHIVE_ENTRIES:
                    raise PackageError("A csomag túl sok fájlt tartalmaz.", code="ARCHIVE_TOO_MANY_FILES")

                for info in infos:
                    if info.is_dir():
                        continue
                    total_uncompressed += max(0, info.file_size)
                    if total_uncompressed > MAX_ARCHIVE_UNCOMPRESSED_BYTES:
                        raise PackageError(
                            "A csomag mérete meghaladja a biztonsági korlátot.",
                            code="ARCHIVE_TOO_LARGE",
                        )

                    dest = _validate_zip_member(info, staging)
                    rel = info.filename
                    if rel not in ("meta.json", "family.db", "trash.json", "undo.json") and not rel.startswith("media/"):
                        raise PackageError(
                            "A csomag nem támogatott fájlt tartalmaz.",
                            code="UNEXPECTED_ARCHIVE_ENTRY",
                        )

                    dest.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info, "r") as src, dest.open("wb") as dst:
                        shutil.copyfileobj(src, dst)
        except zipfile.BadZipFile as exc:
            logger.warning("Corrupt zip archive rejected: %s", exc)
            raise PackageError(
                "A .ftree archívum sérült vagy hibás.",
                code="CORRUPT_ARCHIVE",
                hint="Tölts be egy korábbi, ép biztonsági mentést.",
            ) from exc
        except OSError as exc:
            logger.exception("IO error while unpacking archive")
            raise PackageError(
                "Nem sikerült kicsomagolni a .ftree fájlt.",
                code="PACKAGE_UNPACK_ERROR",
            ) from exc

        staged_meta_file = staging / "meta.json"
        raw_meta: dict[str, object] | None = None
        if staged_meta_file.is_file():
            try:
                loaded_meta = json.loads(staged_meta_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning("Corrupt meta.json inside archive: %s", exc)
                raise PackageError(
                    "A csomag metaadatai sérültek vagy olvashatatlanok.",
                    code="INVALID_PACKAGE_META",
                    hint="A .ftree fájl megsérülhetett. Próbálj meg egy másik mentést betölteni.",
                ) from exc
            if not isinstance(loaded_meta, dict):
                raise PackageError(
                    "A csomag metaadatai hibás szerkezetűek.",
                    code="INVALID_PACKAGE_META",
                )
            raw_meta = loaded_meta

        checksums_enforced, legacy_warning = _verify_staged_checksums(staging, raw_meta)
        # A modern package must authenticate every sidecar it carries. Legacy
        # packages without an enforced checksum manifest remain backward compatible.
        if checksums_enforced:
            raw_checksums = raw_meta.get("checksums") if isinstance(raw_meta, dict) else None
            for sidecar_name in ("trash.json", "undo.json"):
                sidecar_path = staging / sidecar_name
                if sidecar_path.exists() and (
                    not isinstance(raw_checksums, dict) or sidecar_name not in raw_checksums
                ):
                    raise PackageError(
                        f"A csomag {sidecar_name} fájljához hiányzik az ellenőrzőösszeg.",
                        code="CHECKSUM_MISMATCH",
                    )
        # Legacy packages predate sidecar state; missing files start empty.
        try:
            ensure_workspace_state_files(staging)
        except WorkspaceRecoveryError as exc:
            raise PackageError(
                "A csomag Lomtár vagy Undo oldalfájlja sérült vagy érvénytelen.",
                code="INVALID_WORKSPACE_STATE",
                hint="Az aktív családfa változatlan maradt. Próbálj meg egy ép .ftree mentést betölteni.",
            ) from exc

        staged_db = staging / "family.db"
        if not staged_db.is_file():
            raise PackageError(
                "A csomagból hiányzik a családfa adatbázisa.",
                code="MISSING_DATABASE",
            )

        # Validate SQLite integrity, foreign-key consistency & apply forward schema migrations
        try:
            conn = connect_sqlite(staged_db)
            try:
                integrity = conn.execute("PRAGMA integrity_check;").fetchone()[0]
                if integrity != "ok":
                    raise PackageError(
                        "A csomagban lévő adatbázis sérült.",
                        code="CORRUPT_DATABASE",
                    )
                fk_violations = conn.execute("PRAGMA foreign_key_check;").fetchall()
                if fk_violations:
                    raise PackageError(
                        "A csomagban lévő adatbázis kapcsolati hivatkozásai sérültek.",
                        code="CORRUPT_DATABASE",
                    )
                schema_ver = ensure_schema(conn)
                if schema_ver >= 5:
                    required_columns = {"id", "child_id", "union_id", "relation_type", "created_at"}
                    table_rows = conn.execute("PRAGMA table_info(unknown_parent_slots);").fetchall()
                    actual_columns = {str(row["name"]) for row in table_rows}
                    if not table_rows or not required_columns.issubset(actual_columns):
                        raise PackageError(
                            "A csomag adatbázisának v5 sémája hiányos vagy sérült.",
                            code="INVALID_DATABASE_SCHEMA",
                            hint="A családfa adatbázisa nem tartalmazza az összes szükséges ismeretlen-szülői mezőt. Az aktív családfa változatlan maradt.",
                        )
                try:
                    FamilyRepository(conn).ensure_parent_child_graph_acyclic()
                except ConflictError as exc:
                    raise PackageError(
                        "A csomag körkörös szülő–gyermek kapcsolatokat tartalmaz.",
                        code="INVALID_PARENT_CHILD_CYCLE",
                    ) from exc
                person_count = int(conn.execute("SELECT COUNT(*) FROM persons;").fetchone()[0])
                union_count = int(conn.execute("SELECT COUNT(*) FROM unions;").fetchone()[0])
                relation_count = int(conn.execute("SELECT COUNT(*) FROM parent_child;").fetchone()[0])
                name_row = conn.execute(
                    "SELECT value FROM tree_settings WHERE key = 'tree_name';"
                ).fetchone()
                avatar_rows = conn.execute(
                    "SELECT DISTINCT avatar_path FROM persons WHERE avatar_path != '';"
                ).fetchall()
                referenced_media = {str(r["avatar_path"]).lstrip("/") for r in avatar_rows}
            finally:
                conn.close()
        except PackageError:
            raise
        except sqlite3.DatabaseError as exc:
            logger.warning("SQLite error while validating imported package: %s", exc)
            raise PackageError(
                "A csomagban található adatbázis sérült vagy nem olvasható.",
                code="INVALID_DATABASE",
                hint="Ellenőrizd, hogy ép .ftree fájlt választottál-e ki.",
            ) from exc

        # Older archives may not contain sidecars. Create compatible empty ones
        # before collecting tombstone media references and pruning the staging tree.
        ensure_workspace_state_files(staging)
        referenced_media.update(_trash_referenced_media(staging))
        # A restoring marker is a transaction record: if SQLite contains the
        # restored person, it must be exactly the saved person, including name.
        trash_state = read_state_file(staging, "trash")
        if trash_state["items"]:
            conn = connect_sqlite(staged_db)
            try:
                person_fields = (
                    "id", "full_name", "birth_name", "gender", "birth_date",
                    "death_date", "is_living", "avatar_path", "notes",
                    "created_at", "updated_at",
                )
                for item in trash_state["items"]:
                    if item.get("status") != "restoring":
                        continue
                    payload = item.get("payload")
                    saved_person = payload.get("person") if isinstance(payload, dict) else None
                    if not isinstance(saved_person, dict):
                        raise PackageError(
                            "A visszaállítás alatt álló Lomtár-bejegyzés személyadatai érvénytelenek.",
                            code="INVALID_RESTORING_TOMBSTONE",
                        )
                    live = conn.execute(
                        "SELECT * FROM persons WHERE id = ?;", (item["person_id"],)
                    ).fetchone()
                    if live is not None and not all(
                        field in saved_person and live[field] == saved_person[field]
                        for field in person_fields
                    ):
                        raise PackageError(
                            "A csomag visszaállítás alatt álló Lomtár-bejegyzése nem egyezik az adatbázis személyrekordjával.",
                            code="RESTORING_TOMBSTONE_MISMATCH",
                        )
            finally:
                conn.close()

        # If checksums were enforced, verify no tampered/unlisted media file exists for referenced avatars
        if checksums_enforced and raw_meta is not None:
            raw_cs = raw_meta.get("checksums") or {}
            if isinstance(raw_cs, dict):
                for rel in referenced_media:
                    candidate = staging / rel
                    if candidate.is_file() and rel not in raw_cs:
                        raise PackageError(
                            "A csomag egy ellenőrizetlen portréképet tartalmaz, ezért a betöltés megszakadt.",
                            code="CHECKSUM_MISMATCH",
                            hint="A csomag fájllistája nem egyezik a tartalommal.",
                        )

        # Prune any unreferenced media files inside staging so imported workspace stays tidy
        resolved_staging = staging.resolve()
        staged_media_root = resolved_staging / "media"
        if staged_media_root.is_dir():
            for path in list(staged_media_root.rglob("*")):
                if path.is_file():
                    rel = path.relative_to(resolved_staging).as_posix()
                    if rel not in referenced_media:
                        path.unlink(missing_ok=True)

        (staging / "media" / "avatars").mkdir(parents=True, exist_ok=True)

        staged_meta = read_workspace_meta(staging)
        now = utc_now_iso()
        final_meta = TreeMeta(
            format=FORMAT_NAME,
            format_version=FORMAT_VERSION,
            schema_version=schema_ver,
            tree_name=str(name_row["value"]) if name_row else staged_meta.tree_name,
            app_version=__version__,
            created_at=staged_meta.created_at or now,
            updated_at=now,
            person_count=person_count,
            union_count=union_count,
            relation_count=relation_count,
            checksum_algorithm=CHECKSUM_ALGORITHM,
            checksums={},
        )
        write_workspace_meta(staging, final_meta)
        final_meta = finalize_workspace(staging)
        # Capture the metadata from this replacement transaction while its
        # workspace lock is still held; do not reread a potentially newer workspace.
        installed_metadata = replace_workspace(workspace_dir, staging)
        final_meta = TreeMeta(**installed_metadata)

    return final_meta, legacy_warning


def import_ftree_package(archive_path: Path, workspace_dir: Path) -> TreeMeta:
    """Validate and unpack a .ftree ZIP archive into workspace_dir atomically."""
    meta, _warning = import_ftree_package_checked(archive_path, workspace_dir)
    return meta
