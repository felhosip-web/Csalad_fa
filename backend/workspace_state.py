"""Versioned, durable workspace sidecar files for trash and undo state."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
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
    if kind == "undo":
        generation = value.get("undo_generation", 0)
        if type(generation) is not int or generation < 0:
            raise WorkspaceRecoveryError("Az undo.json generációszáma érvénytelen.")
    entries = value.get(collection_key)
    if not isinstance(entries, list):
        raise WorkspaceRecoveryError(f"A {filename} {collection_key} mezője nem lista.")
    seen: set[str] = set()

    def require_row(row: Any, required: dict[str, type | tuple[type, ...]], label: str) -> None:
        if not isinstance(row, dict):
            raise WorkspaceRecoveryError(f"A {filename} {label} mezője nem objektum.")
        for field, expected_type in required.items():
            if field not in row or not isinstance(row[field], expected_type):
                raise WorkspaceRecoveryError(
                    f"A {filename} {label}.{field} mezője hiányzik vagy érvénytelen."
                )

    person_schema = {
        "id": str, "full_name": str, "birth_name": str, "gender": str,
        "birth_date": str, "death_date": str, "avatar_path": str, "notes": str,
        "created_at": str, "updated_at": str,
    }
    union_schema = {
        "id": str, "partner1_id": str, "partner2_id": (str, type(None)),
        "status": str, "start_date": str, "end_date": str, "notes": str,
        "created_at": str, "updated_at": str,
    }
    relation_schema = {
        "child_id": str, "parent_id": str, "union_id": (str, type(None)),
        "relation_type": str, "created_at": str,
    }
    slot_schema = {
        "id": str, "child_id": str, "union_id": (str, type(None)),
        "relation_type": str, "created_at": str,
    }
    person_source_schema = {
        "person_id": str, "source_id": str, "citation_note": str, "created_at": str,
    }
    metadata_schema = {"entity_type": str, "entity_id": str, "payload_json": str}

    for entry in entries:
        require_row(entry, {id_key: str}, "bejegyzés")
        entry_id = entry[id_key]
        if not entry_id or entry_id in seen:
            raise WorkspaceRecoveryError(f"A {filename} bejegyzésazonosítója hiányzik vagy ismétlődik.")
        seen.add(entry_id)
        if kind != "trash" or "status" not in entry:
            continue

        status = entry.get("status")
        if not isinstance(status, str) or status not in {
            "pending", "deleted", "restoring", "restored", "purging", "permanently_deleted", "quarantined"
        }:
            raise WorkspaceRecoveryError(f"A {filename} egyik bejegyzésének állapota érvénytelen.")
        if status == "quarantined":
            require_row(entry, {"quarantine_reason": str, "quarantine_at": str}, "karantén")
            continue
        require_row(entry, {"person_id": str}, "bejegyzés")
        if not entry["person_id"]:
            raise WorkspaceRecoveryError(f"A {filename} egyik bejegyzéséből hiányzik a személyazonosító.")
        if status == "permanently_deleted":
            continue
        if status == "purging" and "payload" not in entry:
            paths = entry.get("purge_media_paths", [])
            if not isinstance(paths, list) or any(not isinstance(path, str) for path in paths):
                raise WorkspaceRecoveryError(f"A {filename} purge_media_paths mezője érvénytelen.")
            continue

        payload = entry.get("payload")
        require_row(payload, {"person": dict}, "payload")
        person = payload["person"]
        require_row(person, person_schema, "payload.person")
        if (
            not person["id"]
            or person["id"] != entry["person_id"]
            or type(person.get("is_living")) not in (bool, int)
            or person["is_living"] not in (0, 1)
        ):
            raise WorkspaceRecoveryError(
                f"A {filename} személyazonosítója vagy életbenléti jelzője érvénytelen."
            )

        payload_fields = {
            "unions_before": union_schema,
            "relations": relation_schema,
            "unknown_parent_slots": slot_schema,
            "person_sources": person_source_schema,
            "gedcom_metadata": metadata_schema,
        }
        for field, schema in payload_fields.items():
            rows = payload.get(field)
            if not isinstance(rows, list):
                raise WorkspaceRecoveryError(
                    f"A {filename} payload.{field} mezője hiányzik vagy nem lista."
                )
            for index, row in enumerate(rows):
                require_row(row, schema, f"payload.{field}[{index}]")

        if status in {"deleted", "restoring", "restored"}:
            after_fields = {
                "unions_after": union_schema,
                "relations_after": relation_schema,
                "unknown_parent_slots_after": slot_schema,
            }
            for field, schema in after_fields.items():
                rows = entry.get(field)
                if not isinstance(rows, list):
                    raise WorkspaceRecoveryError(
                        f"A {filename} {field} mezője hiányzik vagy nem lista."
                    )
                for index, row in enumerate(rows):
                    require_row(row, schema, f"{field}[{index}]")
    return value


def empty_state_document(kind: str, workspace_id: str) -> dict[str, Any]:
    if kind not in {"trash", "undo"}:
        raise ValueError("Unknown workspace state kind")
    return {
        "format": TRASH_FORMAT if kind == "trash" else UNDO_FORMAT,
        "format_version": STATE_FORMAT_VERSION,
        "workspace_id": workspace_id,
        "revision": 0,
        **({"undo_generation": 0} if kind == "undo" else {}),
        "items" if kind == "trash" else "operations": [],
    }


def read_state_file(
    workspace_dir: str | Path,
    kind: str,
    *,
    quarantine_invalid_trash_items: bool = False,
) -> dict[str, Any]:
    if kind not in {"trash", "undo"}:
        raise ValueError("Unknown workspace state kind")
    path = Path(workspace_dir) / (TRASH_FILE if kind == "trash" else UNDO_FILE)
    if path.is_symlink() or not path.is_file():
        raise WorkspaceRecoveryError(f"A {path.name} hiányzik vagy nem szabályos fájl.")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkspaceRecoveryError(f"A {path.name} hiányzik vagy sérült.") from exc

    # Backward compatibility: pre-generation v1 undo.json files start at
    # generation zero. The normalized value is persisted on the next write.
    if kind == "undo" and isinstance(value, dict):
        value.setdefault("undo_generation", 0)

    if not quarantine_invalid_trash_items or kind != "trash":
        return _validate_document(value, kind=kind)

    if not isinstance(value, dict) or not isinstance(value.get("items"), list):
        return _validate_document(value, kind=kind)
    # Validate the document envelope separately. Envelope/I/O failures remain
    # fatal; only an individually malformed tombstone is eligible for quarantine.
    _validate_document({**value, "items": []}, kind=kind)
    normalized: list[dict[str, Any]] = []
    quarantined_any = False
    seen: set[str] = set()
    for raw_item in value["items"]:
        try:
            _validate_document({**value, "items": [raw_item]}, kind=kind)
            item = raw_item
            item_id = item.get("trash_item_id") if isinstance(item, dict) else None
            if isinstance(item_id, str) and item_id in seen:
                raise WorkspaceRecoveryError("Ismétlődő tombstone-azonosító.")
        except WorkspaceRecoveryError as exc:
            raw_mapping = raw_item if isinstance(raw_item, dict) else {}
            item_id = raw_mapping.get("trash_item_id")
            if not isinstance(item_id, str) or not item_id or item_id in seen:
                item_id = uuid.uuid4().hex
            item = {
                **raw_mapping,
                "trash_item_id": item_id,
                "status": "quarantined",
                "quarantine_reason": str(exc),
                "quarantine_at": datetime.now(timezone.utc).isoformat(),
                "quarantine_previous_status": (
                    raw_mapping.get("status")
                    if isinstance(raw_mapping.get("status"), str) else "invalid"
                ),
                "quarantine_original_entry": raw_item,
                "_quarantine_pending": True,
            }
            quarantined_any = True
        if isinstance(item_id, str):
            seen.add(item_id)
        normalized.append(item)
    result = _validate_document({**value, "items": normalized}, kind=kind)
    if quarantined_any:
        result["_quarantine_pending"] = True
    return result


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
        current = read_state_file(
            workspace_dir,
            kind,
            quarantine_invalid_trash_items=(kind == "trash"),
        )
        if validated["workspace_id"] != current["workspace_id"]:
            raise WorkspaceRecoveryError(f"A {path.name} workspace-azonosítója nem változtatható meg.")
        if expected_revision is not None and current["revision"] != expected_revision:
            raise WorkspaceRecoveryError(f"A {path.name} revíziója időközben megváltozott.")
        if validated["revision"] != current["revision"] + 1:
            raise WorkspaceRecoveryError(f"A {path.name} új revíziójának pontosan eggyel kell nőnie.")
        if kind == "undo":
            current_generation = current.get("undo_generation", 0)
            next_generation = validated.get("undo_generation", 0)
            if next_generation < current_generation:
                raise WorkspaceRecoveryError(
                    "Az Undo generációja nem csökkenthető."
                )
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
    trash = read_state_file(
        root, "trash", quarantine_invalid_trash_items=True
    ) if trash_path.exists() else None
    undo = read_state_file(root, "undo") if undo_path.exists() else None
    if trash and undo and trash["workspace_id"] != undo["workspace_id"]:
        raise WorkspaceRecoveryError("A Lomtár és az Undo másik workspace-hez tartozik.")
    if trash and trash.pop("_quarantine_pending", False):
        trash["revision"] += 1
        for item in trash["items"]:
            item.pop("_quarantine_pending", None)
        _atomic_write(trash_path, trash)
    workspace_id = (
        trash["workspace_id"] if trash else
        undo["workspace_id"] if undo else
        str(uuid.uuid4())
    )
    if trash is None:
        _atomic_write(trash_path, empty_state_document("trash", workspace_id))
    if undo is None:
        _atomic_write(undo_path, empty_state_document("undo", workspace_id))
