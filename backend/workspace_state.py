"""Versioned, durable workspace sidecar files for trash and undo state."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import uuid
from typing import Any

from .models import WorkspaceRecoveryError

TRASH_FILE = "trash.json"
UNDO_FILE = "undo.json"
TRASH_FORMAT = "csaladfa-trash"
UNDO_FORMAT = "csaladfa-undo"
STATE_FORMAT_VERSION = 1

_PERSON_TEXT_FIELDS = (
    "id", "full_name", "birth_name", "gender", "birth_date", "death_date",
    "avatar_path", "notes", "created_at", "updated_at",
)
_UNION_ROW = (
    ("id", "partner1_id", "status", "start_date", "end_date", "notes", "created_at", "updated_at"),
    ("partner2_id",),
)
_RELATION_ROW = (("child_id", "parent_id", "relation_type", "created_at"), ("union_id",))
_SLOT_ROW = (("id", "child_id", "relation_type", "created_at"), ("union_id",))
_PAYLOAD_ROWS = {
    "unions_before": _UNION_ROW,
    "relations": _RELATION_ROW,
    "unknown_parent_slots": _SLOT_ROW,
    "person_sources": (("person_id", "source_id", "citation_note", "created_at"), ()),
    "gedcom_metadata": (("entity_type", "entity_id", "payload_json"), ()),
}
_AFTER_ROWS = {
    "unions_after": _UNION_ROW,
    "relations_after": _RELATION_ROW,
    "unknown_parent_slots_after": _SLOT_ROW,
}


def _has_text_fields(row: Any, required: tuple[str, ...], nullable: tuple[str, ...] = ()) -> bool:
    return (
        isinstance(row, dict)
        and all(isinstance(row.get(key), str) for key in required)
        and all(key in row and isinstance(row[key], (str, type(None))) for key in nullable)
    )


def _validate_tombstone_rows(
    container: dict[str, Any], schemas: dict[str, tuple[tuple[str, ...], tuple[str, ...]]]
) -> None:
    for key, (required, nullable) in schemas.items():
        rows = container.get(key, [])
        if not isinstance(rows, list) or any(
            not _has_text_fields(row, required, nullable) for row in rows
        ):
            raise WorkspaceRecoveryError(f"A {TRASH_FILE} egyik {key} mezője érvénytelen.")


def _fsync_directory(path: Path) -> None:
    if os.name == "nt":
        # Windows does not support opening directories with os.open for fsync.
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    fd = os.open(path, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _validate_document(value: Any, *, kind: str) -> dict[str, Any]:
    filename = TRASH_FILE if kind == "trash" else UNDO_FILE
    expected_format = TRASH_FORMAT if kind == "trash" else UNDO_FORMAT
    collection_key = "items" if kind == "trash" else "operations"
    id_key = "trash_item_id" if kind == "trash" else "operation_id"
    if not isinstance(value, dict):
        raise WorkspaceRecoveryError(f"A {filename} gyökéreleme nem objektum.")
    if value.get("format") != expected_format:
        raise WorkspaceRecoveryError(f"A {filename} formátumazonosítója érvénytelen.")
    if type(value.get("format_version")) is not int or value["format_version"] != STATE_FORMAT_VERSION:
        raise WorkspaceRecoveryError(f"A {filename} verziója nem támogatott.")
    workspace_id = value.get("workspace_id")
    try:
        parsed_workspace_id = uuid.UUID(workspace_id) if isinstance(workspace_id, str) else None
    except (ValueError, AttributeError):
        parsed_workspace_id = None
    if parsed_workspace_id is None or str(parsed_workspace_id) != workspace_id:
        raise WorkspaceRecoveryError(f"A {filename} workspace-azonosítója érvénytelen.")
    revision = value.get("revision")
    if type(revision) is not int or revision < 0:
        raise WorkspaceRecoveryError(f"A {filename} revíziószáma érvénytelen.")
    entries = value.get(collection_key)
    if not isinstance(entries, list):
        raise WorkspaceRecoveryError(f"A {filename} {collection_key} mezője nem lista.")
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise WorkspaceRecoveryError(f"A {filename} egyik bejegyzése nem objektum.")
        entry_id = entry.get(id_key)
        if not isinstance(entry_id, str) or not entry_id or entry_id in seen:
            raise WorkspaceRecoveryError(f"A {filename} bejegyzésazonosítója hiányzik vagy ismétlődik.")
        seen.add(entry_id)
        if kind == "trash" and "status" in entry:
            status = entry.get("status")
            if not isinstance(status, str) or status not in {"pending", "deleted", "restored", "permanently_deleted"}:
                raise WorkspaceRecoveryError(f"A {filename} egyik bejegyzésének állapota érvénytelen.")
            person_id = entry.get("person_id")
            if not isinstance(person_id, str) or not person_id:
                raise WorkspaceRecoveryError(f"A {filename} egyik bejegyzéséből hiányzik a személyazonosító.")
            if status in {"pending", "deleted", "restored"}:
                payload = entry.get("payload")
                person = payload.get("person") if isinstance(payload, dict) else None
                if (
                    not _has_text_fields(person, _PERSON_TEXT_FIELDS)
                    or person["id"] != person_id
                    or type(person.get("is_living")) not in (bool, int)
                    or person["is_living"] not in (0, 1)
                ):
                    raise WorkspaceRecoveryError(f"A {filename} egyik személy-adatcsomagja hiányzik vagy érvénytelen.")
                _validate_tombstone_rows(payload, _PAYLOAD_ROWS)
                _validate_tombstone_rows(entry, _AFTER_ROWS)
    return value


def empty_state_document(kind: str, workspace_id: str) -> dict[str, Any]:
    if kind not in {"trash", "undo"}:
        raise ValueError("Unknown workspace state kind")
    return {
        "format": TRASH_FORMAT if kind == "trash" else UNDO_FORMAT,
        "format_version": STATE_FORMAT_VERSION,
        "workspace_id": workspace_id,
        "revision": 0,
        "items" if kind == "trash" else "operations": [],
    }


def read_state_file(workspace_dir: str | Path, kind: str) -> dict[str, Any]:
    if kind not in {"trash", "undo"}:
        raise ValueError("Unknown workspace state kind")
    path = Path(workspace_dir) / (TRASH_FILE if kind == "trash" else UNDO_FILE)
    if path.is_symlink() or not path.is_file():
        raise WorkspaceRecoveryError(f"A {path.name} hiányzik vagy nem szabályos fájl.")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkspaceRecoveryError(f"A {path.name} hiányzik vagy sérült.") from exc
    return _validate_document(value, kind=kind)


def _atomic_write(path: Path, document: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(document, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    fd, temp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        _fsync_directory(path.parent)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise


def write_state_file(
    workspace_dir: str | Path,
    kind: str,
    document: dict[str, Any],
    *,
    expected_revision: int | None = None,
) -> dict[str, Any]:
    if kind not in {"trash", "undo"}:
        raise ValueError("Unknown workspace state kind")
    # Import locally to avoid workspace.py <-> workspace_state.py import cycle.
    from .workspace import workspace_operation

    with workspace_operation(workspace_dir):
        path = Path(workspace_dir) / (TRASH_FILE if kind == "trash" else UNDO_FILE)
        validated = _validate_document(document, kind=kind)
        current = read_state_file(workspace_dir, kind)
        if validated["workspace_id"] != current["workspace_id"]:
            raise WorkspaceRecoveryError(f"A {path.name} workspace-azonosítója nem változtatható meg.")
        if expected_revision is not None and current["revision"] != expected_revision:
            raise WorkspaceRecoveryError(f"A {path.name} revíziója időközben megváltozott.")
        if validated["revision"] != current["revision"] + 1:
            raise WorkspaceRecoveryError(f"A {path.name} új revíziójának pontosan eggyel kell nőnie.")
        _atomic_write(path, validated)
        return validated


def ensure_workspace_state_files(workspace_dir: str | Path) -> None:
    """Create missing sidecars, but fail closed on corruption or workspace mismatch."""
    root = Path(workspace_dir)
    root.mkdir(parents=True, exist_ok=True)
    trash_path = root / TRASH_FILE
    undo_path = root / UNDO_FILE
    # is_symlink() also detects dangling links; never replace an unsafe path as
    # though it were a missing sidecar.
    if trash_path.is_symlink() or undo_path.is_symlink():
        raise WorkspaceRecoveryError("A Lomtár vagy Undo oldalfájl szimbolikus hivatkozás.")
    trash = read_state_file(root, "trash") if trash_path.exists() else None
    undo = read_state_file(root, "undo") if undo_path.exists() else None
    if trash and undo and trash["workspace_id"] != undo["workspace_id"]:
        raise WorkspaceRecoveryError("A Lomtár és az Undo másik workspace-hez tartozik.")
    workspace_id = (
        trash["workspace_id"] if trash else
        undo["workspace_id"] if undo else
        str(uuid.uuid4())
    )
    if trash is None:
        _atomic_write(trash_path, empty_state_document("trash", workspace_id))
    if undo is None:
        _atomic_write(undo_path, empty_state_document("undo", workspace_id))
