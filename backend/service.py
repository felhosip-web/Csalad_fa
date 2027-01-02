"""Domain service layer with genealogy invariants, quick-add flows, and packaging."""

from __future__ import annotations

from dataclasses import dataclass
from functools import wraps
import hashlib
import json
from pathlib import Path
import sqlite3
import shutil
import tempfile
import uuid
from typing import Any

from .cloud_storage import BackblazeB2Storage
from .db import connect_sqlite
from .gedcom import export_gedcom_text, parse_gedcom_bytes
from .media import (
    delete_media_file,
    resolve_media_path,
    save_portrait_image,
)
from .models import (
    ConflictError,
    NotFoundError,
    PackageError,
    ParentChild,
    Person,
    UnionRecord,
    ValidationError,
    WorkspaceRecoveryError,
    WorkspaceSwapError,
)
from .package import (
    export_ftree_package,
    finalize_workspace,
    import_ftree_package_checked,
    initialize_workspace,
    read_workspace_meta,
    write_workspace_meta,
)
from .repository import FamilyRepository
from .validators import (
    normalize_partial_date,
    normalize_text,
    parse_bool_flag,
    utc_now_iso,
    validate_date_order,
    validate_gender,
    validate_relation_type,
    validate_required_name,
    validate_source_type,
    validate_union_status,
)
from .workspace import replace_workspace, workspace_operation
from .workspace_state import TRASH_FILE, UNDO_FILE, read_state_file, write_state_file


@dataclass
class _UndoSnapshot:
    label: str
    undo_generation: int
    db_bytes: bytes
    meta_bytes: bytes
    trash_bytes: bytes
    undo_bytes: bytes
    media_backups: dict[str, bytes]


MAX_UNDO_STEPS = 25


def _validate_json_nesting_depth(value: Any, *, max_depth: int = 250) -> None:
    """Reject metadata too deep for Python's recursive JSON encoder, iteratively."""
    pending = [(value, 0)]
    while pending:
        current, depth = pending.pop()
        if depth > max_depth:
            raise PackageError(
                "A GEDCOM struktúra túl mély a biztonságos adatmentéshez.",
                code="GEDCOM_NESTING_LIMIT",
            )
        if isinstance(current, dict):
            pending.extend((child, depth + 1) for child in current.values())
        elif isinstance(current, (list, tuple)):
            pending.extend((child, depth + 1) for child in current)


def _workspace_synchronized(method):
    @wraps(method)
    def synchronized(self, *args, **kwargs):
        with workspace_operation(self.workspace_dir):
            # Reconcile interrupted tombstone transitions before *any* service
            # operation. This prevents a later mutation from changing the rows
            # that recovery uses as the delete/restore commit marker.
            self._recover_pending_tombstones()
            return method(self, *args, **kwargs)

    return synchronized


class FamilyTreeService:
    """High-level genealogy operations over a portable workspace directory."""

    def __init__(self, workspace_dir: str | Path) -> None:
        self.workspace_dir = Path(workspace_dir)
        with workspace_operation(self.workspace_dir):
            self.db_path = initialize_workspace(self.workspace_dir)
        self.b2_storage = BackblazeB2Storage(self.workspace_dir)
        self._undo_stack: list[_UndoSnapshot] = []
        with workspace_operation(self.workspace_dir):
            self._recover_pending_tombstones()

    def _repo(self) -> tuple[Any, FamilyRepository]:
        conn = connect_sqlite(self.db_path)
        return conn, FamilyRepository(conn)

    def _prepare_undo(
        self, label: str, *, media_paths: list[str] | None = None
    ) -> _UndoSnapshot:
        """Prepare a rollback snapshot without changing the visible undo history."""
        return self._make_undo_snapshot(label, media_paths=media_paths)

    def _discard_stale_undo_snapshots(self) -> None:
        """Drop process-local snapshots invalidated by another service instance."""
        generation = read_state_file(self.workspace_dir, "undo").get("undo_generation", 0)
        self._undo_stack[:] = [
            snapshot for snapshot in self._undo_stack
            if not isinstance(snapshot, _UndoSnapshot)
            or snapshot.undo_generation == generation
        ]

    def _commit_undo(self, snapshot: _UndoSnapshot) -> None:
        """Publish an undo snapshot without fallible I/O after the data commit."""
        # The snapshot already captured the generation while the workspace lock
        # was held. Prune against that value; never read the sidecar here because
        # callers may publish only after their SQLite transaction has committed.
        self._undo_stack[:] = [
            existing for existing in self._undo_stack
            if not isinstance(existing, _UndoSnapshot)
            or existing.undo_generation == snapshot.undo_generation
        ]
        self._undo_stack.append(snapshot)
        if len(self._undo_stack) > MAX_UNDO_STEPS:
            self._undo_stack.pop(0)

    def _push_undo(self, label: str, *, media_paths: list[str] | None = None) -> None:
        """Save and publish an undo snapshot for legacy non-transactional callers."""
        self._commit_undo(self._prepare_undo(label, media_paths=media_paths))

    def _make_undo_snapshot(
        self, label: str, *, media_paths: list[str] | None = None
    ) -> _UndoSnapshot:
        with tempfile.TemporaryDirectory(prefix="ftree_undo_") as tmp_dir:
            snap_path = Path(tmp_dir) / "snap.db"
            src_conn = connect_sqlite(self.db_path)
            try:
                dst_conn = sqlite3.connect(str(snap_path))
                try:
                    src_conn.backup(dst_conn)
                    dst_conn.commit()
                finally:
                    dst_conn.close()
            finally:
                src_conn.close()
            db_bytes = snap_path.read_bytes()

        media_backups: dict[str, bytes] = {}
        for rel in media_paths or []:
            if not rel:
                continue
            try:
                target = resolve_media_path(self.workspace_dir, rel)
                if target.is_file():
                    media_backups[rel] = target.read_bytes()
            except ValidationError:
                pass

        undo_document = read_state_file(self.workspace_dir, "undo")
        return _UndoSnapshot(
            label=label,
            undo_generation=undo_document.get("undo_generation", 0),
            db_bytes=db_bytes,
            meta_bytes=(self.workspace_dir / "meta.json").read_bytes(),
            trash_bytes=(self.workspace_dir / TRASH_FILE).read_bytes(),
            undo_bytes=(self.workspace_dir / UNDO_FILE).read_bytes(),
            media_backups=media_backups,
        )

    @_workspace_synchronized
    def _advance_undo_generation(self) -> int:
        """Durably invalidate all snapshots created before a destructive boundary."""
        current = read_state_file(self.workspace_dir, "undo")
        updated = {
            **current,
            "revision": current["revision"] + 1,
            "undo_generation": current.get("undo_generation", 0) + 1,
            "operations": [],
        }
        write_state_file(
            self.workspace_dir,
            "undo",
            updated,
            expected_revision=current["revision"],
        )
        self._undo_stack.clear()
        return updated["undo_generation"]

    @_workspace_synchronized
    def undo_last_action(self) -> dict[str, Any]:
        """Restore the workspace to the state prior to the latest mutation."""
        if not self._undo_stack:
            raise ValidationError("Nincs visszavonható művelet.")
        snap = self._undo_stack[-1]
        current_undo = read_state_file(self.workspace_dir, "undo")
        current_generation = current_undo.get("undo_generation", 0)
        if snap.undo_generation != current_generation:
            # This also protects service instances that retained an old
            # process-local stack when another instance invalidated Undo.
            self._undo_stack.clear()
            raise ValidationError(
                "A korábbi Undo-előzmény érvényét vesztette egy végleges adatkezelési művelet miatt."
            )
        with tempfile.TemporaryDirectory(prefix="ftree_undo_") as tmp_dir:
            staged = Path(tmp_dir) / "workspace"
            staged.mkdir()
            (staged / "family.db").write_bytes(snap.db_bytes)
            (staged / "meta.json").write_bytes(snap.meta_bytes)
            (staged / TRASH_FILE).write_bytes(snap.trash_bytes)
            # Snapshot restoration must never roll back the durable generation
            # barrier. Preserve the current value in the staged sidecar.
            snapshot_undo = json.loads(snap.undo_bytes.decode("utf-8"))
            snapshot_undo["undo_generation"] = current_generation
            (staged / UNDO_FILE).write_text(
                json.dumps(snapshot_undo, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
                encoding="utf-8",
            )
            current_media = self.workspace_dir / "media"
            if current_media.is_dir():
                shutil.copytree(current_media, staged / "media")
            else:
                (staged / "media").mkdir()
            for rel, data in snap.media_backups.items():
                target = staged / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            finalize_workspace(staged)
            try:
                replace_workspace(
                    self.workspace_dir, staged, preserve_undo_generation=True
                )
            except WorkspaceSwapError as exc:
                if exc.committed:
                    self._undo_stack.pop()
                raise

        self._undo_stack.pop()

        return {
            "undone_label": snap.label,
            "message": f"Visszavonva: {snap.label}",
            "tree": self.get_tree_snapshot(),
        }

    # --- Tree & Metadata ---
    @_workspace_synchronized
    def get_tree_snapshot(self, search: str = "") -> dict[str, Any]:
        self._discard_stale_undo_snapshots()
        conn, repo = self._repo()
        try:
            all_persons = repo.list_persons()
            persons = all_persons if not search else repo.list_persons(search=search)
            unions = repo.list_unions()
            relations = repo.list_parent_child()
            unknown_parent_slots = repo.list_unknown_parent_slots()
            sources = repo.list_sources()
            person_sources = repo.list_person_sources()
            gedcom_metadata = repo.list_gedcom_metadata()
            meta = read_workspace_meta(self.workspace_dir)
            meta.tree_name = repo.get_tree_name()
            meta.person_count = len(all_persons)
            meta.union_count = len(unions)
            meta.relation_count = len(relations)
            stable_data: dict[str, Any] = {
                "meta": meta.to_dict(),
                "persons": [person.to_dict() for person in all_persons],
                "unions": [union.to_dict() for union in unions],
                "parent_child": [relation.to_dict() for relation in relations],
                "unknown_parent_slots": [slot.to_dict() for slot in unknown_parent_slots],
                "sources": [source.to_dict() for source in sources],
                "person_sources": [link.to_dict() for link in person_sources],
                "gedcom_metadata": gedcom_metadata,
            }
            media_dir = self.workspace_dir / "media"
            if media_dir.is_dir():
                stable_data["media_files"] = [
                    {
                        "path": item.relative_to(media_dir).as_posix(),
                        "size": item.stat().st_size,
                        "mtime_ns": item.stat().st_mtime_ns,
                    }
                    for item in sorted(media_dir.rglob("*"))
                    if item.is_file()
                ]
            workspace_revision = hashlib.sha256(
                json.dumps(
                    stable_data, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                ).encode("utf-8")
            ).hexdigest()
            return {
                "meta": meta.to_dict(),
                "persons": [person.to_dict() for person in persons],
                "unions": [union.to_dict() for union in unions],
                "parent_child": [relation.to_dict() for relation in relations],
                "unknown_parent_slots": [slot.to_dict() for slot in unknown_parent_slots],
                "sources": [source.to_dict() for source in sources],
                "person_sources": [link.to_dict() for link in person_sources],
                "workspace_revision": workspace_revision,
                "undo": {
                    "can_undo": len(self._undo_stack) > 0,
                    "last_label": self._undo_stack[-1].label if self._undo_stack else "",
                    "steps_available": len(self._undo_stack),
                },
            }
        finally:
            conn.close()

    @_workspace_synchronized
    def rename_tree(self, tree_name: str) -> dict[str, Any]:
        clean_name = validate_required_name(tree_name, "Családfa neve")
        conn, repo = self._repo()
        try:
            repo.set_tree_name(clean_name)
        finally:
            conn.close()
        meta = read_workspace_meta(self.workspace_dir)
        meta.tree_name = clean_name
        meta.updated_at = utc_now_iso()
        write_workspace_meta(self.workspace_dir, meta)
        return meta.to_dict()

    @_workspace_synchronized
    def create_new_tree(self, tree_name: str = "Új családfa") -> dict[str, Any]:
        clean_name = validate_required_name(tree_name, "Családfa neve")
        with tempfile.TemporaryDirectory(prefix="ftree_new_") as tmp_dir:
            staged = Path(tmp_dir) / "workspace"
            initialize_workspace(staged, tree_name=clean_name)
            (staged / "media" / "avatars").mkdir(parents=True, exist_ok=True)
            finalize_workspace(staged)
            try:
                replace_workspace(self.workspace_dir, staged)
            except WorkspaceSwapError as exc:
                if exc.committed:
                    self.db_path = self.workspace_dir / "family.db"
                    self._undo_stack.clear()
                raise
        self.db_path = self.workspace_dir / "family.db"
        self._undo_stack.clear()
        return self.get_tree_snapshot()

    # --- Person CRUD ---
    @_workspace_synchronized
    def list_persons(self, search: str = "") -> list[dict[str, Any]]:
        conn, repo = self._repo()
        try:
            return [p.to_dict() for p in repo.list_persons(search=search)]
        finally:
            conn.close()

    @_workspace_synchronized
    def create_person(self, payload: dict[str, Any]) -> dict[str, Any]:
        cleaned = self._validate_person_payload(payload, partial=False)
        self._push_undo(f"Személy felvétele: {cleaned['full_name']}")
        conn, repo = self._repo()
        try:
            person = repo.create_person(**cleaned)
            return person.to_dict()
        finally:
            conn.close()

    @_workspace_synchronized
    def update_person(self, person_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        cleaned = self._validate_person_payload(payload, partial=True)
        self._recover_pending_tombstones()
        conn, repo = self._repo()
        try:
            existing = repo.get_person(person_id)
            final_birth = cleaned.get("birth_date", existing.birth_date)
            final_death = cleaned.get("death_date", existing.death_date)
            validate_date_order(
                final_birth,
                final_death,
                earlier_label="Születési dátum",
                later_label="Halálozási dátum",
            )
            if final_death:
                if "is_living" in payload and cleaned.get("is_living") is True:
                    raise ValidationError("Élő személyhez nem adható meg halálozási dátum.")
                if "death_date" in cleaned and "is_living" not in payload:
                    cleaned["is_living"] = False

            self._push_undo(f"Adatok módosítása: {existing.full_name}")
            person = repo.update_person(person_id, cleaned)
            return person.to_dict()
        finally:
            conn.close()

    def _trash_document(self) -> dict[str, Any]:
        return read_state_file(
            self.workspace_dir, "trash", quarantine_invalid_trash_items=True
        )

    def _write_trash_items(self, current: dict[str, Any], items: list[dict[str, Any]]) -> dict[str, Any]:
        updated = {
            key: value for key, value in current.items()
            if key != "_quarantine_pending"
        }
        updated["revision"] = current["revision"] + 1
        updated["items"] = [
            {key: value for key, value in item.items() if key != "_quarantine_pending"}
            for item in items
        ]
        return write_state_file(
            self.workspace_dir, "trash", updated, expected_revision=current["revision"]
        )

    def _recover_pending_tombstones(self) -> None:
        """Reconcile interrupted deletes and restores against the live SQLite rows."""
        current = self._trash_document()
        changed = bool(current.pop("_quarantine_pending", False))
        items: list[dict[str, Any]] = []
        conn, _repo = self._repo()
        try:
            for item in current["items"]:
                status = item.get("status")
                item.pop("_quarantine_pending", None)
                if status == "quarantined":
                    items.append(item)
                    continue
                if status == "purging":
                    items.append(item)
                    continue
                if status not in {"pending", "deleted", "restoring"}:
                    items.append(item)
                    continue
                live = conn.execute(
                    "SELECT * FROM persons WHERE id = ?;", (item["person_id"],)
                ).fetchone()
                if status == "pending":
                    if live is not None:
                        # SQLite did not commit the delete; discard the prepared payload.
                        changed = True
                        continue
                    payload = item.get("payload", {})
                    unions_before = payload.get("unions_before", [])
                    union_ids = [str(row["id"]) for row in unions_before]
                    unions_after = conn.execute(
                        f"SELECT * FROM unions WHERE id IN ({','.join('?' for _ in union_ids)}) ORDER BY id;"
                        if union_ids else "SELECT * FROM unions WHERE 0;",
                        union_ids,
                    ).fetchall()
                    relations_after = []
                    for row in payload.get("relations", []):
                        live_relation = conn.execute(
                            "SELECT * FROM parent_child WHERE child_id = ? AND parent_id = ?;",
                            (row["child_id"], row["parent_id"]),
                        ).fetchone()
                        if live_relation is not None:
                            relations_after.append(dict(live_relation))
                    slots_after = []
                    for row in payload.get("unknown_parent_slots", []):
                        live_slot = conn.execute(
                            "SELECT * FROM unknown_parent_slots WHERE id = ?;", (row["id"],)
                        ).fetchone()
                        if live_slot is not None:
                            slots_after.append(dict(live_slot))
                    item = {
                        **item,
                        "status": "deleted",
                        "deleted_at": item.get("prepared_at", utc_now_iso()),
                        "unions_after": [dict(row) for row in unions_after],
                        "relations_after": relations_after,
                        "unknown_parent_slots_after": slots_after,
                    }
                    items.append(item)
                    changed = True
                    continue
                # A restore is first marked "restoring" in the sidecar. Because
                # every service operation runs recovery under the workspace lock,
                # no later mutation can alter the restored row before this marker
                # is finalized. Missing row means SQLite did not commit; an
                # unexpected row means fail closed rather than losing the tombstone.
                saved_person = item.get("payload", {}).get("person", {})
                person_fields = (
                    "id", "full_name", "birth_name", "gender", "birth_date",
                    "death_date", "is_living", "avatar_path", "notes",
                    "created_at", "updated_at",
                )
                exact_match = live is not None and isinstance(saved_person, dict) and all(
                    key in saved_person and live[key] == saved_person[key]
                    for key in person_fields
                )
                if status == "restoring":
                    if live is None:
                        item = {**item, "status": "deleted"}
                    elif exact_match:
                        item = {**item, "status": "restored", "restored_at": utc_now_iso()}
                    else:
                        item = {
                            **item,
                            "status": "quarantined",
                            "quarantine_previous_status": "restoring",
                            "quarantine_reason": (
                                "A visszaállítás közben talált SQLite-személyrekord nem egyezik "
                                "a tombstone-ban megőrzött adatokkal."
                            ),
                            "quarantine_at": utc_now_iso(),
                        }
                    changed = True
                elif exact_match:
                    # Compatibility recovery for a restore committed by an older
                    # version before the explicit "restoring" state existed.
                    item = {**item, "status": "restored", "restored_at": utc_now_iso()}
                    changed = True
                items.append(item)
        finally:
            conn.close()
        if changed:
            self._write_trash_items(current, items)
        for item in list(self._trash_document()["items"]):
            if item.get("status") == "purging":
                self._finish_purge_item(item["trash_item_id"])

    def _finish_purge_item(self, trash_item_id: str) -> None:
        current = self._trash_document()
        item = next((row for row in current["items"] if row.get("trash_item_id") == trash_item_id), None)
        if item is None or item.get("status") != "purging":
            return
        payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
        person = payload.get("person") if isinstance(payload.get("person"), dict) else {}
        avatar = person.get("avatar_path") if isinstance(person.get("avatar_path"), str) else ""
        paths = item.get("purge_media_paths")
        if not isinstance(paths, list):
            paths = [avatar] if avatar else []
            marker = {k: v for k, v in item.items() if k not in {"payload", "unions_after", "relations_after", "unknown_parent_slots_after"}}
            marker["purge_media_paths"] = paths
            current = self._write_trash_items(current, [marker if row.get("trash_item_id") == trash_item_id else row for row in current["items"]])
        for media_path in paths:
            if isinstance(media_path, str) and media_path and not self._avatar_is_referenced(media_path):
                delete_media_file(self.workspace_dir, media_path)
        latest = self._trash_document()
        final = {"trash_item_id": item["trash_item_id"], "person_id": item["person_id"], "status": "permanently_deleted", "permanently_deleted_at": item.get("purge_started_at") or utc_now_iso()}
        self._write_trash_items(latest, [final if row.get("trash_item_id") == trash_item_id else row for row in latest["items"]])

    @_workspace_synchronized
    def get_trash_snapshot(self) -> dict[str, Any]:
        self._recover_pending_tombstones()
        current = self._trash_document()
        return {"items": [row for row in current["items"] if row.get("status") == "deleted"], "revision": current["revision"]}

    @_workspace_synchronized
    def list_trash(self) -> list[dict[str, Any]]:
        return self.get_trash_snapshot()["items"]

    @_workspace_synchronized
    def list_quarantined_trash(self) -> list[dict[str, Any]]:
        """Return quarantined tombstones for diagnostics without exposing them to restore."""
        self._recover_pending_tombstones()
        return [
            {
                "trash_item_id": item.get("trash_item_id"),
                "person_id": item.get("person_id"),
                "status": "quarantined",
                "reason": item.get("quarantine_reason", "Ismeretlen adatintegritási hiba."),
                "quarantined_at": item.get("quarantine_at"),
                "previous_status": item.get("quarantine_previous_status"),
            }
            for item in self._trash_document()["items"]
            if item.get("status") == "quarantined"
        ]

    @_workspace_synchronized
    def delete_person(self, person_id: str) -> dict[str, Any]:
        self._recover_pending_tombstones()
        conn, repo = self._repo()
        current = self._trash_document()
        item_id = uuid.uuid4().hex
        try:
            existing = repo.get_person(person_id)
            if any(
                item.get("person_id") == person_id and item.get("status") == "deleted"
                for item in current["items"]
            ):
                raise ConflictError(
                    "Ehhez a személyazonosítóhoz már tartozik törlési előzmény.",
                    code="PERSON_TOMBSTONE_EXISTS",
                )

            union_rows = conn.execute(
                "SELECT * FROM unions WHERE partner1_id = ? OR partner2_id = ? ORDER BY id;",
                (person_id, person_id),
            ).fetchall()
            union_ids = [str(row["id"]) for row in union_rows]
            relation_rows = conn.execute(
                """SELECT * FROM parent_child
                   WHERE child_id = ? OR parent_id = ?
                      OR union_id IN (SELECT id FROM unions WHERE partner1_id = ? OR partner2_id = ?)
                   ORDER BY child_id, parent_id;""",
                (person_id, person_id, person_id, person_id),
            ).fetchall()
            slot_rows = conn.execute(
                """SELECT * FROM unknown_parent_slots
                   WHERE child_id = ?
                      OR union_id IN (SELECT id FROM unions WHERE partner1_id = ? OR partner2_id = ?)
                   ORDER BY id;""",
                (person_id, person_id, person_id),
            ).fetchall()
            source_rows = conn.execute(
                "SELECT * FROM person_sources WHERE person_id = ? ORDER BY source_id;",
                (person_id,),
            ).fetchall()
            metadata_rows = conn.execute(
                """SELECT entity_type, entity_id, payload_json FROM gedcom_metadata
                   WHERE (entity_type = 'person' AND entity_id = ?)
                      OR (entity_type = 'union' AND entity_id IN
                          (SELECT id FROM unions WHERE partner1_id = ? OR partner2_id = ?))
                   ORDER BY entity_type, entity_id;""",
                (person_id, person_id, person_id),
            ).fetchall()

            payload = {
                "person": existing.to_dict(),
                "unions_before": [dict(row) for row in union_rows],
                "relations": [dict(row) for row in relation_rows],
                "unknown_parent_slots": [dict(row) for row in slot_rows],
                "person_sources": [dict(row) for row in source_rows],
                "gedcom_metadata": [dict(row) for row in metadata_rows],
            }
            prepared_at = utc_now_iso()
            item = {
                "trash_item_id": item_id,
                "person_id": person_id,
                "status": "pending",
                "prepared_at": prepared_at,
                "payload": payload,
            }
            self._push_undo(
                f"Személy Lomtárba helyezése: {existing.full_name}",
                media_paths=[existing.avatar_path] if existing.avatar_path else None,
            )
            self._write_trash_items(current, [*current["items"], item])

            try:
                deleted = repo.delete_person(person_id)
            except Exception:
                # The pending entry is safe to remove if SQLite still contains the person.
                latest = self._trash_document()
                remaining = [row for row in latest["items"] if row["trash_item_id"] != item_id]
                self._write_trash_items(latest, remaining)
                raise

            after_rows = conn.execute(
                f"SELECT * FROM unions WHERE id IN ({','.join('?' for _ in union_ids)}) ORDER BY id;"
                if union_ids else "SELECT * FROM unions WHERE 0;",
                union_ids,
            ).fetchall()
            after_relations = []
            for before_row in relation_rows:
                after_row = conn.execute(
                    "SELECT * FROM parent_child WHERE child_id = ? AND parent_id = ?;",
                    (before_row["child_id"], before_row["parent_id"]),
                ).fetchone()
                if after_row is not None:
                    after_relations.append(dict(after_row))
            after_slots = []
            for before_row in slot_rows:
                after_row = conn.execute(
                    "SELECT * FROM unknown_parent_slots WHERE id = ?;", (before_row["id"],)
                ).fetchone()
                if after_row is not None:
                    after_slots.append(dict(after_row))
            item["status"] = "deleted"
            item["deleted_at"] = utc_now_iso()
            item["unions_after"] = [dict(row) for row in after_rows]
            item["relations_after"] = [dict(row) for row in after_relations]
            item["unknown_parent_slots_after"] = [dict(row) for row in after_slots]
            latest = self._trash_document()
            latest_items = [
                item if row["trash_item_id"] == item_id else row
                for row in latest["items"]
            ]
            self._write_trash_items(latest, latest_items)
            return {"deleted": deleted.to_dict(), "trash_item_id": item_id}
        finally:
            conn.close()

    @_workspace_synchronized
    def permanently_delete_trash_item(self, trash_item_id: str, expected_revision: int) -> dict[str, Any]:
        self._recover_pending_tombstones()
        current = self._trash_document()
        if type(expected_revision) is not int or expected_revision != current["revision"]:
            raise ConflictError("A Lomtár időközben megváltozott. Frissítsd a listát.", code="TRASH_REVISION_CONFLICT")
        item = next((row for row in current["items"] if row.get("trash_item_id") == trash_item_id and row.get("status") == "deleted"), None)
        if item is None:
            raise NotFoundError("A Lomtár-bejegyzés nem található.")
        generation = self._advance_undo_generation()
        marker = {**item, "status": "purging", "purge_started_at": utc_now_iso(), "purge_generation": generation}
        self._write_trash_items(current, [marker if row.get("trash_item_id") == trash_item_id else row for row in current["items"]])
        self._finish_purge_item(trash_item_id)
        return {"purged": [trash_item_id], "revision": self._trash_document()["revision"]}

    @_workspace_synchronized
    def permanently_delete_all_trash(self, expected_revision: int) -> dict[str, Any]:
        self._recover_pending_tombstones()
        current = self._trash_document()
        if type(expected_revision) is not int or expected_revision != current["revision"]:
            raise ConflictError("A Lomtár időközben megváltozott. Frissítsd a listát.", code="TRASH_REVISION_CONFLICT")
        targets = [row for row in current["items"] if row.get("status") == "deleted"]
        if not targets:
            return {"purged": [], "revision": current["revision"]}
        generation = self._advance_undo_generation()
        ids = {row["trash_item_id"] for row in targets}
        now = utc_now_iso()
        marked = [{**row, "status": "purging", "purge_started_at": now, "purge_generation": generation} if row.get("trash_item_id") in ids else row for row in current["items"]]
        self._write_trash_items(current, marked)
        for item_id in sorted(ids):
            self._finish_purge_item(item_id)
        return {"purged": sorted(ids), "revision": self._trash_document()["revision"]}

    @_workspace_synchronized
    def restore_person_from_trash(self, trash_item_id: str) -> dict[str, Any]:
        self._recover_pending_tombstones()
        current = self._trash_document()
        item = next(
            (row for row in current["items"]
             if row["trash_item_id"] == trash_item_id and row.get("status") == "deleted"),
            None,
        )
        if item is None:
            raise NotFoundError("A kiválasztott Lomtár-bejegyzés nem található.")
        payload = item.get("payload")
        if not isinstance(payload, dict) or not isinstance(payload.get("person"), dict):
            raise ValidationError("A Lomtár-bejegyzés adatszerkezete sérült.", code="INVALID_TRASH_PAYLOAD")

        person = payload["person"]
        person_id = str(person["id"])
        avatar_path = str(person.get("avatar_path") or "")
        if avatar_path:
            avatar_file = resolve_media_path(self.workspace_dir, avatar_path)
            if not avatar_file.is_file():
                raise ConflictError(
                    "A visszaállítandó személy portréképe hiányzik a munkaterületről.",
                    code="RESTORE_MEDIA_MISSING",
                )
        preflight_conn, _preflight_repo = self._repo()
        try:
            if preflight_conn.execute(
                "SELECT 1 FROM persons WHERE id = ?;", (person_id,)
            ).fetchone():
                raise ConflictError(
                    "A személy azonosítója már használatban van.",
                    code="RESTORE_PERSON_ID_CONFLICT",
                )
        finally:
            preflight_conn.close()
        undo_snapshot = self._prepare_undo(
            f"Személy visszaállítása: {person.get('full_name', person_id)}",
            media_paths=[avatar_path] if avatar_path else None,
        )
        # Persist the in-flight transition before touching SQLite. Startup or the
        # next request can now distinguish an interrupted restore from a deleted
        # tombstone and safely reconcile it before any subsequent mutation.
        restoring_items = [
            {**row, "status": "restoring", "restore_started_at": utc_now_iso()}
            if row["trash_item_id"] == trash_item_id else row
            for row in current["items"]
        ]
        current = self._write_trash_items(current, restoring_items)

        conn, _repo = self._repo()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            if conn.execute("SELECT 1 FROM persons WHERE id = ?;", (person_id,)).fetchone():
                raise ConflictError("A személy azonosítója már használatban van.", code="RESTORE_PERSON_ID_CONFLICT")

            before_unions = payload.get("unions_before", [])
            after_unions = item.get("unions_after", [])
            after_by_id = {str(row["id"]): row for row in after_unions}
            for old_union in before_unions:
                union_id = str(old_union["id"])
                live = conn.execute("SELECT * FROM unions WHERE id = ?;", (union_id,)).fetchone()
                expected = after_by_id.get(union_id)
                if (dict(live) if live is not None else None) != expected:
                    raise ConflictError(
                        "Egy érintett párkapcsolat időközben megváltozott; a visszaállítás nem írhatja felül.",
                        code="RESTORE_UNION_CONFLICT",
                    )

            for row in payload.get("relations", []):
                for endpoint in (str(row["child_id"]), str(row["parent_id"])):
                    if endpoint != person_id and not conn.execute(
                        "SELECT 1 FROM persons WHERE id = ?;", (endpoint,)
                    ).fetchone():
                        raise ConflictError(
                            "Egy kapcsolódó személy már nem található; a teljes visszaállítás nem biztonságos.",
                            code="RESTORE_DEPENDENCY_MISSING",
                        )
            for row in payload.get("person_sources", []):
                if not conn.execute(
                    "SELECT 1 FROM sources WHERE id = ?;", (row["source_id"],)
                ).fetchone():
                    raise ConflictError(
                        "Egy hivatkozott forrás már nem található; előbb állítsd helyre a forrást.",
                        code="RESTORE_SOURCE_MISSING",
                    )
            restored_union_ids = {str(row["id"]) for row in before_unions}
            for row in payload.get("unknown_parent_slots", []):
                if str(row["child_id"]) != person_id and not conn.execute(
                    "SELECT 1 FROM persons WHERE id = ?;", (row["child_id"],)
                ).fetchone():
                    raise ConflictError(
                        "Egy ismeretlen szülői helyhez tartozó gyermek már nem található.",
                        code="RESTORE_DEPENDENCY_MISSING",
                    )
                union_id = row.get("union_id")
                if union_id and str(union_id) not in restored_union_ids and not conn.execute(
                    "SELECT 1 FROM unions WHERE id = ?;", (union_id,)
                ).fetchone():
                    raise ConflictError(
                        "Egy ismeretlen szülői hely párkapcsolata már nem található.",
                        code="RESTORE_DEPENDENCY_MISSING",
                    )

            conn.execute(
                """INSERT INTO persons
                   (id, full_name, birth_name, gender, birth_date, death_date, is_living,
                    avatar_path, notes, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);""",
                (person["id"], person["full_name"], person["birth_name"], person["gender"],
                 person["birth_date"], person["death_date"], 1 if person["is_living"] else 0,
                 person["avatar_path"], person["notes"], person["created_at"], person["updated_at"]),
            )
            for union in before_unions:
                conn.execute(
                    """INSERT INTO unions
                       (id, partner1_id, partner2_id, status, start_date, end_date, notes, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(id) DO UPDATE SET
                         partner1_id=excluded.partner1_id, partner2_id=excluded.partner2_id,
                         status=excluded.status, start_date=excluded.start_date, end_date=excluded.end_date,
                         notes=excluded.notes, created_at=excluded.created_at, updated_at=excluded.updated_at;""",
                    (union["id"], union["partner1_id"], union["partner2_id"], union["status"],
                     union["start_date"], union["end_date"], union["notes"], union["created_at"], union["updated_at"]),
                )
            relations_after = {
                (str(row["child_id"]), str(row["parent_id"])): row
                for row in item.get("relations_after", [])
            }
            for row in payload.get("relations", []):
                key = (str(row["child_id"]), str(row["parent_id"]))
                live = conn.execute(
                    "SELECT * FROM parent_child WHERE child_id = ? AND parent_id = ?;", key
                ).fetchone()
                expected = relations_after.get(key)
                if (dict(live) if live is not None else None) != expected:
                    raise ConflictError(
                        "Egy szülő–gyermek kapcsolat időközben megváltozott; a visszaállítás nem írhatja felül.",
                        code="RESTORE_RELATION_CONFLICT",
                    )
                relation_union_id = row.get("union_id")
                if relation_union_id is not None:
                    relation_union = conn.execute(
                        "SELECT partner1_id, partner2_id FROM unions WHERE id = ?;",
                        (relation_union_id,),
                    ).fetchone()
                    if relation_union is None:
                        raise ConflictError(
                            "Egy visszaállítandó szülő–gyermek kapcsolat párkapcsolata már nem található.",
                            code="RESTORE_RELATION_UNION_MISSING",
                        )
                    if str(row["parent_id"]) not in (
                        str(relation_union["partner1_id"]),
                        str(relation_union["partner2_id"]) if relation_union["partner2_id"] is not None else "",
                    ):
                        raise ConflictError(
                            "A visszaállítandó szülő nem tagja a hivatkozott párkapcsolatnak.",
                            code="RESTORE_RELATION_UNION_MISMATCH",
                        )
                if live is None:
                    conn.execute(
                        """INSERT INTO parent_child (child_id, parent_id, union_id, relation_type, created_at)
                           VALUES (?, ?, ?, ?, ?);""",
                        (row["child_id"], row["parent_id"], relation_union_id, row["relation_type"], row["created_at"]),
                    )
                else:
                    conn.execute(
                        """UPDATE parent_child SET union_id = ?, relation_type = ?, created_at = ?
                           WHERE child_id = ? AND parent_id = ?;""",
                        (relation_union_id, row["relation_type"], row["created_at"], row["child_id"], row["parent_id"]),
                    )
            # Validate the complete resulting graph, not only each restored edge
            # in isolation: intervening relations may have formed a cycle.
            FamilyRepository(conn).ensure_parent_child_graph_acyclic()
            slots_after = {str(row["id"]): row for row in item.get("unknown_parent_slots_after", [])}
            for row in payload.get("unknown_parent_slots", []):
                live = conn.execute(
                    "SELECT * FROM unknown_parent_slots WHERE id = ?;", (row["id"],)
                ).fetchone()
                expected = slots_after.get(str(row["id"]))
                if (dict(live) if live is not None else None) != expected:
                    raise ConflictError(
                        "Egy ismeretlen szülői hely időközben megváltozott; a visszaállítás nem írhatja felül.",
                        code="RESTORE_UNKNOWN_SLOT_CONFLICT",
                    )
                if live is None:
                    conn.execute(
                        """INSERT INTO unknown_parent_slots (id, child_id, union_id, relation_type, created_at)
                           VALUES (?, ?, ?, ?, ?);""",
                        (row["id"], row["child_id"], row["union_id"], row["relation_type"], row["created_at"]),
                    )
                else:
                    conn.execute(
                        """UPDATE unknown_parent_slots SET child_id = ?, union_id = ?, relation_type = ?, created_at = ?
                           WHERE id = ?;""",
                        (row["child_id"], row["union_id"], row["relation_type"], row["created_at"], row["id"]),
                    )
            for row in payload.get("person_sources", []):
                conn.execute(
                    """INSERT INTO person_sources (person_id, source_id, citation_note, created_at)
                       VALUES (?, ?, ?, ?);""",
                    (row["person_id"], row["source_id"], row["citation_note"], row["created_at"]),
                )
            for row in payload.get("gedcom_metadata", []):
                conn.execute(
                    """INSERT INTO gedcom_metadata (entity_type, entity_id, payload_json)
                       VALUES (?, ?, ?) ON CONFLICT(entity_type, entity_id)
                       DO UPDATE SET payload_json=excluded.payload_json;""",
                    (row["entity_type"], row["entity_id"], row["payload_json"]),
                )
            conn.commit()
            # The snapshot predates both the restoring marker and DB mutation.
            # Publishing it after the DB commit makes Undo restore the exact
            # pre-restore database and sidecar state without creating phantom
            # undo entries for failed restores.
            self._commit_undo(undo_snapshot)
        except Exception:
            conn.rollback()
            try:
                latest = self._trash_document()
                reverted = [
                    {key: value for key, value in row.items() if key != "restore_started_at"} | {"status": "deleted"}
                    if row["trash_item_id"] == trash_item_id and row.get("status") == "restoring" else row
                    for row in latest["items"]
                ]
                if reverted != latest["items"]:
                    self._write_trash_items(latest, reverted)
            except Exception:
                # Leave the durable restoring marker in place; the next request
                # will reconcile it before allowing any further mutation.
                pass
            raise
        finally:
            conn.close()

        latest = self._trash_document()
        latest_items = [
            {**row, "status": "restored", "restored_at": utc_now_iso()}
            if row["trash_item_id"] == trash_item_id and row.get("status") == "restoring" else row
            for row in latest["items"]
        ]
        self._write_trash_items(latest, latest_items)
        return {"restored_person_id": person_id, "message": "A személy és a megőrzött kapcsolatai visszaálltak."}

    @_workspace_synchronized
    def upload_person_avatar(self, person_id: str, raw_bytes: bytes) -> dict[str, Any]:
        self._recover_pending_tombstones()
        conn, repo = self._repo()
        saved_path = ""
        try:
            existing = repo.get_person(person_id)
            media_info = save_portrait_image(self.workspace_dir, raw_bytes)
            saved_path = str(media_info["avatar_path"])
            self._push_undo(
                f"Portrékép módosítása: {existing.full_name}",
                media_paths=[existing.avatar_path] if existing.avatar_path else None,
            )
            updated = repo.update_person(
                person_id,
                {"avatar_path": saved_path},
            )
        except Exception:
            if saved_path:
                delete_media_file(self.workspace_dir, saved_path)
            raise
        finally:
            conn.close()

        if (
            existing.avatar_path
            and existing.avatar_path != updated.avatar_path
            and not self._avatar_is_referenced(existing.avatar_path)
        ):
            delete_media_file(self.workspace_dir, existing.avatar_path)

        return {"person": updated.to_dict(), "media": media_info}

    @_workspace_synchronized
    def remove_person_avatar(self, person_id: str) -> dict[str, Any]:
        self._recover_pending_tombstones()
        conn, repo = self._repo()
        try:
            existing = repo.get_person(person_id)
            if not existing.avatar_path:
                return existing.to_dict()
            self._push_undo(
                f"Portrékép eltávolítása: {existing.full_name}",
                media_paths=[existing.avatar_path],
            )
            updated = repo.update_person(person_id, {"avatar_path": ""})
        finally:
            conn.close()
        if not self._avatar_is_referenced(existing.avatar_path):
            delete_media_file(self.workspace_dir, existing.avatar_path)
        return updated.to_dict()

    def _avatar_is_referenced(self, avatar_path: str) -> bool:
        """Check live-person and recoverable-tombstone references before unlinking media."""
        if not avatar_path:
            return False
        normalized_path = avatar_path.lstrip("/")
        conn, _repo = self._repo()
        try:
            live_paths = conn.execute(
                "SELECT avatar_path FROM persons WHERE avatar_path != '';"
            ).fetchall()
            if any(
                isinstance(row["avatar_path"], str)
                and row["avatar_path"].lstrip("/") == normalized_path
                for row in live_paths
            ):
                return True
        finally:
            conn.close()
        for item in self._trash_document()["items"]:
            if item.get("status") not in {
                "pending", "deleted", "restoring", "purging", "quarantined"
            }:
                continue
            payload = item.get("payload")
            person = payload.get("person") if isinstance(payload, dict) else None
            if (
                isinstance(person, dict)
                and isinstance(person.get("avatar_path"), str)
                and person["avatar_path"].lstrip("/") == normalized_path
            ):
                return True
            original = item.get("quarantine_original_entry")
            original_payload = original.get("payload") if isinstance(original, dict) else None
            original_person = (
                original_payload.get("person") if isinstance(original_payload, dict) else None
            )
            if (
                isinstance(original_person, dict)
                and isinstance(original_person.get("avatar_path"), str)
                and original_person["avatar_path"].lstrip("/") == normalized_path
            ):
                return True
        return False

    @_workspace_synchronized
    def get_person_bundle(self, person_id: str) -> dict[str, Any]:
        """Return a person with parents, unions, children, and computed full/half siblings."""
        conn, repo = self._repo()
        try:
            person = repo.get_person(person_id)
            all_persons = {p.id: p for p in repo.list_persons()}

            # Parents
            parent_links = repo.get_parents_of(person_id)
            parents = [
                {
                    **link.to_dict(),
                    "person": all_persons[link.parent_id].to_dict(),
                }
                for link in parent_links
                if link.parent_id in all_persons
            ]

            # Unions + partners + children per union
            unions = repo.list_unions_for_person(person_id)
            union_entries: list[dict[str, Any]] = []
            children_in_unions: set[str] = set()
            for union in unions:
                partner_id = (
                    union.partner2_id
                    if union.partner1_id == person_id
                    else union.partner1_id
                )
                partner = all_persons[partner_id].to_dict() if partner_id and partner_id in all_persons else None
                u_children_links = repo.get_children_of_union(union.id)
                u_children = []
                for cl in u_children_links:
                    if cl.parent_id == person_id and cl.child_id in all_persons:
                        children_in_unions.add(cl.child_id)
                        u_children.append(
                            {
                                **cl.to_dict(),
                                "person": all_persons[cl.child_id].to_dict(),
                            }
                        )
                union_entries.append(
                    {
                        **union.to_dict(),
                        "partner": partner,
                        "children": u_children,
                    }
                )

            # All children (including those not linked to a union)
            child_links = repo.get_children_of(person_id)
            children = [
                {
                    **link.to_dict(),
                    "person": all_persons[link.child_id].to_dict(),
                }
                for link in child_links
                if link.child_id in all_persons
            ]

            # Compute full and half siblings via shared parents
            my_parent_ids = {link.parent_id for link in parent_links}
            sibling_shared_parents: dict[str, set[str]] = {}
            for pid in my_parent_ids:
                for sibling_link in repo.get_children_of(pid):
                    if sibling_link.child_id == person_id:
                        continue
                    sibling_shared_parents.setdefault(sibling_link.child_id, set()).add(pid)

            siblings = []
            for sib_id, shared_pids in sibling_shared_parents.items():
                if sib_id not in all_persons:
                    continue
                sib_parent_ids = {l.parent_id for l in repo.get_parents_of(sib_id)}
                is_full = (
                    len(my_parent_ids) >= 2
                    and my_parent_ids == sib_parent_ids
                    and len(shared_pids) >= 2
                )
                siblings.append(
                    {
                        "person": all_persons[sib_id].to_dict(),
                        "shared_parent_ids": sorted(shared_pids),
                        "sibling_type": "full" if is_full else "half",
                    }
                )

            sources = repo.get_sources_for_person(person_id)

            return {
                "person": person.to_dict(),
                "parents": parents,
                "unions": union_entries,
                "children": children,
                "siblings": siblings,
                "sources": sources,
            }
        finally:
            conn.close()

    # --- Unions ---
    @_workspace_synchronized
    def create_union(self, payload: dict[str, Any]) -> dict[str, Any]:
        partner1_id = normalize_text(payload.get("partner1_id"))
        raw_p2 = payload.get("partner2_id")
        partner2_id = normalize_text(raw_p2) if raw_p2 else None
        if not partner1_id:
            raise ValidationError("Az első partner megadása kötelező.")
        if partner2_id == "":
            partner2_id = None
        if partner2_id is not None and partner1_id == partner2_id:
            raise ValidationError("Egy személy nem alkothat párkapcsolatot önmagával.")

        status = validate_union_status(payload.get("status"))
        start_date = normalize_partial_date(payload.get("start_date"), field_label="Kezdő dátum")
        end_date = normalize_partial_date(payload.get("end_date"), field_label="Befejező dátum")
        validate_date_order(
            start_date,
            end_date,
            earlier_label="Kezdő dátum",
            later_label="Befejező dátum",
        )
        notes = normalize_text(payload.get("notes"), max_length=2000)

        conn, repo = self._repo()
        try:
            p1 = repo.get_person(partner1_id)
            if partner2_id is not None:
                repo.get_person(partner2_id)
            self._push_undo(f"Kapcsolat felvétele: {p1.full_name}")
            union = repo.create_union(
                partner1_id=partner1_id,
                partner2_id=partner2_id,
                status=status,
                start_date=start_date,
                end_date=end_date,
                notes=notes,
            )
            return union.to_dict()
        finally:
            conn.close()

    @_workspace_synchronized
    def update_union(self, union_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        conn, repo = self._repo()
        try:
            existing = repo.get_union(union_id)
            fields: dict[str, Any] = {}
            if "partner1_id" in payload:
                p1 = normalize_text(payload.get("partner1_id"))
                if not p1:
                    raise ValidationError("Az első partner megadása kötelező.")
                repo.get_person(p1)
                fields["partner1_id"] = p1
            if "partner2_id" in payload:
                raw_p2 = payload.get("partner2_id")
                p2 = normalize_text(raw_p2) if raw_p2 else None
                if p2:
                    repo.get_person(p2)
                fields["partner2_id"] = p2

            final_p1 = fields.get("partner1_id", existing.partner1_id)
            final_p2 = fields.get("partner2_id", existing.partner2_id)
            if final_p2 is not None and final_p1 == final_p2:
                raise ValidationError("A két partner nem lehet ugyanaz a személy.")

            if "status" in payload:
                fields["status"] = validate_union_status(payload.get("status"))
            if "start_date" in payload:
                fields["start_date"] = normalize_partial_date(
                    payload.get("start_date"), field_label="Kezdő dátum"
                )
            if "end_date" in payload:
                fields["end_date"] = normalize_partial_date(
                    payload.get("end_date"), field_label="Befejező dátum"
                )
            validate_date_order(
                fields.get("start_date", existing.start_date),
                fields.get("end_date", existing.end_date),
                earlier_label="Kezdő dátum",
                later_label="Befejező dátum",
            )
            if "notes" in payload:
                fields["notes"] = normalize_text(payload.get("notes"), max_length=2000)

            self._push_undo("Párkapcsolat módosítása")
            updated = repo.update_union(union_id, fields)
            return updated.to_dict()
        finally:
            conn.close()

    @_workspace_synchronized
    def delete_union(self, union_id: str) -> dict[str, Any]:
        conn, repo = self._repo()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            repo.get_union(union_id)
            self._push_undo("Párkapcsolat törlése")
            deleted = repo.delete_union(union_id)
            conn.commit()
            return {"deleted": deleted.to_dict()}
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # --- Parent-Child Relations ---
    @_workspace_synchronized
    def add_parent_child(self, payload: dict[str, Any]) -> dict[str, Any]:
        child_id = normalize_text(payload.get("child_id"))
        parent_id = normalize_text(payload.get("parent_id"))
        raw_union_id = payload.get("union_id")
        union_id = normalize_text(raw_union_id) if raw_union_id else None
        relation_type = validate_relation_type(payload.get("relation_type"))

        if not child_id or not parent_id:
            raise ValidationError("A szülő és a gyermek azonosítója kötelező.")
        if child_id == parent_id:
            raise ValidationError("Egy személy nem lehet saját maga szülője.")

        conn, repo = self._repo()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            repo.get_person(child_id)
            repo.get_person(parent_id)
            if union_id is not None:
                union = repo.get_union(union_id)
                if parent_id not in (union.partner1_id, union.partner2_id):
                    raise ValidationError(
                        "A megadott szülő nem tagja a kiválasztott párkapcsolatnak."
                    )

            repo.ensure_parent_child_cycle_free(parent_id=parent_id, child_id=child_id)
            self._push_undo("Szülő-gyermek kapcsolat rögzítése")
            rel = repo.upsert_parent_child(
                child_id=child_id,
                parent_id=parent_id,
                union_id=union_id,
                relation_type=relation_type,
            )
            conn.commit()
            return rel.to_dict()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @_workspace_synchronized
    def delete_parent_child(self, child_id: str, parent_id: str) -> dict[str, Any]:
        conn, repo = self._repo()
        try:
            repo.get_relation(child_id, parent_id)
            self._push_undo("Szülő-gyermek kapcsolat törlése")
            repo.delete_parent_child(child_id, parent_id)
            return {"deleted": {"child_id": child_id, "parent_id": parent_id}}
        finally:
            conn.close()

    def _require_workspace_revision(self, expected_revision: Any) -> None:
        if not isinstance(expected_revision, str) or not expected_revision.strip():
            raise ValidationError(
                "A munkaterület-revízió hiányzik; frissítsd a családfát.",
                code="WORKSPACE_REVISION_REQUIRED",
            )
        if expected_revision != self._workspace_revision():
            raise ConflictError(
                "A családfa időközben megváltozott vagy lecserélődött. A módosítás nem történt meg; frissítsd az oldalt.",
                code="WORKSPACE_REVISION_MISMATCH",
                hint="A régi böngészőlap adatai már nem tekinthetők aktuálisnak.",
            )

    @_workspace_synchronized
    def add_unknown_parent_slot(self, payload: dict[str, Any]) -> dict[str, Any]:
        self._require_workspace_revision(payload.get("expected_workspace_revision"))
        child_id = normalize_text(payload.get("child_id"))
        raw_union_id = payload.get("union_id")
        union_id = normalize_text(raw_union_id) if raw_union_id else None
        relation_type = validate_relation_type(payload.get("relation_type"))
        if not child_id:
            raise ValidationError("A gyermek azonosítója kötelező.")
        conn, repo = self._repo()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            repo.get_person(child_id)
            if union_id is not None:
                union = repo.get_union(union_id)
                known_parent_links = repo.get_parents_of(child_id)
                if known_parent_links and not any(
                    link.parent_id in (union.partner1_id, union.partner2_id)
                    for link in known_parent_links
                ):
                    raise ValidationError(
                        "A kiválasztott kapcsolat nem tartalmazza a gyermek egyik ismert szülőjét sem."
                    )
            if relation_type == "biological" and sum(
                link.relation_type == "biological" for link in repo.get_parents_of(child_id)
            ) >= 2:
                raise ValidationError(
                    "A gyermekhez már két ismert vér szerinti szülő van rögzítve."
                )
            if any(
                slot.child_id == child_id
                and slot.union_id == union_id
                and slot.relation_type == relation_type
                for slot in repo.list_unknown_parent_slots()
            ):
                raise ConflictError("Ehhez a gyermekhez már rögzítettél ilyen ismeretlen szülői helyet.")
            undo_snapshot = self._prepare_undo("Ismeretlen szülő rögzítése")
            slot = repo.create_unknown_parent_slot(child_id=child_id, union_id=union_id, relation_type=relation_type)
            conn.commit()
            self._commit_undo(undo_snapshot)
            return slot.to_dict()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @_workspace_synchronized
    def delete_unknown_parent_slot(self, slot_id: str, expected_workspace_revision: str) -> dict[str, Any]:
        self._require_workspace_revision(expected_workspace_revision)
        conn, repo = self._repo()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            repo.get_unknown_parent_slot(slot_id)
            undo_snapshot = self._prepare_undo("Ismeretlen szülői hely törlése")
            deleted = repo.delete_unknown_parent_slot(slot_id)
            conn.commit()
            self._commit_undo(undo_snapshot)
            return {"deleted": deleted.to_dict()}
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @_workspace_synchronized
    def resolve_unknown_parent_slot(self, slot_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        self._require_workspace_revision(payload.get("expected_workspace_revision"))
        parent_id = normalize_text(payload.get("parent_id"))
        raw_union_id = payload.get("union_id")
        union_id = normalize_text(raw_union_id) if raw_union_id else None
        if not parent_id:
            raise ValidationError("A szülő személyazonosítója kötelező.")
        conn, repo = self._repo()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            slot = repo.get_unknown_parent_slot(slot_id)
            repo.get_person(parent_id)
            target_union_id = union_id or slot.union_id
            if target_union_id is not None:
                union = repo.get_union(target_union_id)
                if parent_id not in (union.partner1_id, union.partner2_id):
                    raise ValidationError("A megadott szülő nem tagja a kiválasztott kapcsolatnak.")
            repo.ensure_parent_child_cycle_free(parent_id=parent_id, child_id=slot.child_id)
            try:
                repo.get_relation(slot.child_id, parent_id)
            except NotFoundError:
                pass
            else:
                raise ConflictError(
                    "Ez a személy már ismert szülőként kapcsolódik ehhez a gyermekhez. "
                    "A meglévő kapcsolat nem módosult; válaszd ki a megfelelő személyt vagy töröld külön a régi kapcsolatot."
                )
            undo_snapshot = self._prepare_undo("Ismeretlen szülő azonosítása")
            relation = repo.upsert_parent_child(child_id=slot.child_id, parent_id=parent_id, union_id=target_union_id, relation_type=slot.relation_type)
            repo.delete_unknown_parent_slot(slot_id)
            conn.commit()
            self._commit_undo(undo_snapshot)
            return {"relation": relation.to_dict(), "resolved_slot_id": slot_id}
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # --- User-Friendly Quick-Add Workflows ---
    @_workspace_synchronized
    def quick_add_parent(self, child_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Create a new person and immediately link them as parent of child_id."""
        relation_type = validate_relation_type(payload.get("relation_type"))
        raw_union_id = payload.get("union_id")
        if raw_union_id is not None:
            raise ValidationError(
                "Új szülő hozzáadásakor union_id nem adható meg; az új személy még nem tagja meglévő kapcsolatnak."
            )
        person_fields = self._validate_person_payload(payload, partial=False)

        conn, repo = self._repo()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            repo.get_person(child_id)
            self._push_undo(f"Szülő hozzáadása: {person_fields['full_name']}")
            parent = repo.create_person(**person_fields)
            rel = repo.upsert_parent_child(
                child_id=child_id,
                parent_id=parent.id,
                union_id=None,
                relation_type=relation_type,
            )
            conn.commit()
            return {"person": parent.to_dict(), "relation": rel.to_dict()}
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @_workspace_synchronized
    def quick_add_child(self, parent_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Create a new child and attach them to parent_id (and optionally both parents of union_id)."""
        relation_type = validate_relation_type(payload.get("relation_type"))
        raw_union_id = payload.get("union_id")
        union_id = normalize_text(raw_union_id) if raw_union_id else None
        link_both = parse_bool_flag(payload.get("link_both_partners"), default=True)
        person_fields = self._validate_person_payload(payload, partial=False)

        conn, repo = self._repo()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            repo.get_person(parent_id)
            union: UnionRecord | None = None
            if union_id is not None:
                union = repo.get_union(union_id)
                if parent_id not in (union.partner1_id, union.partner2_id):
                    raise ValidationError("A kiválasztott szülő nem része ennek a kapcsolatnak.")

            self._push_undo(f"Gyermek hozzáadása: {person_fields['full_name']}")
            child = repo.create_person(**person_fields)
            relations: list[dict[str, Any]] = []
            rel1 = repo.upsert_parent_child(
                child_id=child.id,
                parent_id=parent_id,
                union_id=union_id,
                relation_type=relation_type,
            )
            relations.append(rel1.to_dict())

            if union is not None and link_both:
                other_parent = (
                    union.partner2_id
                    if union.partner1_id == parent_id
                    else union.partner1_id
                )
                if other_parent is not None:
                    rel2 = repo.upsert_parent_child(
                        child_id=child.id,
                        parent_id=other_parent,
                        union_id=union.id,
                        relation_type=relation_type,
                    )
                    relations.append(rel2.to_dict())

            conn.commit()
            return {"person": child.to_dict(), "relations": relations}
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @_workspace_synchronized
    def quick_add_partner(self, person_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Create a new person and immediately create a union with person_id."""
        status = validate_union_status(payload.get("status"))
        start_date = normalize_partial_date(payload.get("start_date"), field_label="Kezdő dátum")
        end_date = normalize_partial_date(payload.get("end_date"), field_label="Befejező dátum")
        validate_date_order(
            start_date,
            end_date,
            earlier_label="Kezdő dátum",
            later_label="Befejező dátum",
        )
        union_notes = normalize_text(payload.get("union_notes"), max_length=2000)
        person_fields = self._validate_person_payload(payload, partial=False)

        conn, repo = self._repo()
        try:
            repo.get_person(person_id)
            self._push_undo(f"Partner hozzáadása: {person_fields['full_name']}")
            partner = repo.create_person(**person_fields)
            union = repo.create_union(
                partner1_id=person_id,
                partner2_id=partner.id,
                status=status,
                start_date=start_date,
                end_date=end_date,
                notes=union_notes,
            )
            return {"person": partner.to_dict(), "union": union.to_dict()}
        finally:
            conn.close()

    # --- Sources & Citations ---
    @_workspace_synchronized
    def list_sources(self, search: str = "") -> list[dict[str, Any]]:
        conn, repo = self._repo()
        try:
            return [s.to_dict() for s in repo.list_sources(search=search)]
        finally:
            conn.close()

    @_workspace_synchronized
    def create_source(self, payload: dict[str, Any]) -> dict[str, Any]:
        title = validate_required_name(payload.get("title"), "Forrás címe")
        source_type = validate_source_type(payload.get("source_type"))
        reference = normalize_text(
            payload.get("reference"), max_length=500, field_label="Forráshely / hivatkozás"
        )
        notes = normalize_text(
            payload.get("notes"), max_length=5000, field_label="Forrás megjegyzése"
        )
        self._push_undo(f"Forrás felvétele: {title}")
        conn, repo = self._repo()
        try:
            source = repo.create_source(
                source_type=source_type,
                title=title,
                reference=reference,
                notes=notes,
            )
            return source.to_dict()
        finally:
            conn.close()

    @_workspace_synchronized
    def update_source(self, source_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        conn, repo = self._repo()
        try:
            existing = repo.get_source(source_id)
            fields: dict[str, Any] = {}
            if "title" in payload:
                fields["title"] = validate_required_name(payload.get("title"), "Forrás címe")
            if "source_type" in payload:
                fields["source_type"] = validate_source_type(payload.get("source_type"))
            if "reference" in payload:
                fields["reference"] = normalize_text(
                    payload.get("reference"),
                    max_length=500,
                    field_label="Forráshely / hivatkozás",
                )
            if "notes" in payload:
                fields["notes"] = normalize_text(
                    payload.get("notes"),
                    max_length=5000,
                    field_label="Forrás megjegyzése",
                )
            self._push_undo(f"Forrás módosítása: {existing.title}")
            updated = repo.update_source(source_id, fields)
            return updated.to_dict()
        finally:
            conn.close()

    @_workspace_synchronized
    def delete_source(self, source_id: str) -> dict[str, Any]:
        conn, repo = self._repo()
        try:
            existing = repo.get_source(source_id)
            self._push_undo(f"Forrás törlése: {existing.title}")
            deleted = repo.delete_source(source_id)
            return {"deleted": deleted.to_dict()}
        finally:
            conn.close()

    @_workspace_synchronized
    def add_source_to_person(self, person_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        raw_source_id = payload.get("source_id")
        existing_source_id = normalize_text(raw_source_id) if raw_source_id else ""
        citation_note = normalize_text(
            payload.get("citation_note"),
            max_length=500,
            field_label="Részlet / oldalszám",
        )

        conn, repo = self._repo()
        try:
            person = repo.get_person(person_id)
            if existing_source_id:
                source = repo.get_source(existing_source_id)
                self._push_undo(f"Forrás hozzárendelése: {person.full_name}")
            else:
                title = validate_required_name(payload.get("title"), "Forrás címe")
                source_type = validate_source_type(payload.get("source_type"))
                reference = normalize_text(
                    payload.get("reference"),
                    max_length=500,
                    field_label="Forráshely / hivatkozás",
                )
                notes = normalize_text(
                    payload.get("notes"),
                    max_length=5000,
                    field_label="Forrás megjegyzése",
                )
                self._push_undo(f"Forrás rögzítése: {title}")
                source = repo.create_source(
                    source_type=source_type,
                    title=title,
                    reference=reference,
                    notes=notes,
                )

            link = repo.link_person_source(
                person_id=person_id,
                source_id=source.id,
                citation_note=citation_note,
            )
            return {
                "source": source.to_dict(),
                "link": link.to_dict(),
                "sources": repo.get_sources_for_person(person_id),
            }
        finally:
            conn.close()

    @_workspace_synchronized
    def remove_source_from_person(self, person_id: str, source_id: str) -> dict[str, Any]:
        conn, repo = self._repo()
        try:
            person = repo.get_person(person_id)
            exists = conn.execute(
                "SELECT 1 FROM person_sources WHERE person_id = ? AND source_id = ?;",
                (person_id, source_id),
            ).fetchone()
            if exists is None:
                raise NotFoundError("A személyhez tartozó forráshivatkozás nem található.")
            self._push_undo(f"Forrás eltávolítása: {person.full_name}")
            repo.unlink_person_source(person_id, source_id)
            return {
                "removed": {"person_id": person_id, "source_id": source_id},
                "sources": repo.get_sources_for_person(person_id),
            }
        finally:
            conn.close()

    # --- Packaging (.ftree) & GEDCOM (.ged) ---
    @_workspace_synchronized
    def export_package(self, output_path: str | Path) -> Path:
        return export_ftree_package(self.workspace_dir, Path(output_path))

    @_workspace_synchronized
    def import_package(self, archive_path: str | Path) -> dict[str, Any]:
        try:
            meta, warning = import_ftree_package_checked(Path(archive_path), self.workspace_dir)
        except WorkspaceSwapError as exc:
            if exc.committed:
                self._undo_stack.clear()
            raise
        self._undo_stack.clear()
        return {
            "meta": meta.to_dict(),
            "tree": self.get_tree_snapshot(),
            "warning": warning,
        }

    @_workspace_synchronized
    def _workspace_revision(self) -> str:
        return str(self.get_tree_snapshot()["workspace_revision"])

    def _b2_settings_with_revision(self, settings: dict[str, Any]) -> dict[str, Any]:
        return {**settings, "workspace_revision": self._workspace_revision()}

    @_workspace_synchronized
    def get_b2_settings(self) -> dict[str, Any]:
        return self._b2_settings_with_revision(self.b2_storage.get_settings())

    @_workspace_synchronized
    def save_b2_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._b2_settings_with_revision(self.b2_storage.save_settings(payload))

    @_workspace_synchronized
    def test_b2_connection(self) -> dict[str, Any]:
        return self._b2_settings_with_revision(self.b2_storage.test_connection())

    @_workspace_synchronized
    def list_b2_backups(self) -> list[dict[str, Any]]:
        return self.b2_storage.list_backups()

    @_workspace_synchronized
    def create_b2_backup(self, expected: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(expected, dict):
            raise ValidationError(
                "A B2-mentéshez hiányzik a munkamenet-ellenőrzés.",
                code="B2_BACKUP_CONTEXT_REQUIRED",
            )
        current = self.b2_storage.get_settings()
        for field in ("bucket_name", "prefix", "key_id"):
            if str(expected.get(field) or "") != str(current.get(field) or ""):
                raise ConflictError(
                    "A B2-kapcsolat beállításai egy másik böngészőfülön megváltoztak. Frissítsd a mentési panelt, majd próbáld újra.",
                    code="B2_BACKUP_CONTEXT_CHANGED",
                )
        if expected.get("workspace_revision") != self._workspace_revision():
            raise ConflictError(
                "A családfa egy másik munkamenetben megváltozott. Frissítsd az oldalt a mentés előtt.",
                code="B2_WORKSPACE_CHANGED",
            )
        with tempfile.TemporaryDirectory(prefix="ftree_b2_upload_") as tmp_dir:
            archive_path = Path(tmp_dir) / "backup.ftree"
            self.export_package(archive_path)
            tree_name = str(self.get_tree_snapshot()["meta"]["tree_name"])
            return self.b2_storage.upload_backup(tree_name, archive_path)

    @_workspace_synchronized
    def restore_b2_backup(
        self, file_name: str, file_id: str, bucket_id: str
    ) -> dict[str, Any]:
        with tempfile.TemporaryDirectory(prefix="ftree_b2_download_") as tmp_dir:
            archive_path = Path(tmp_dir) / "restore.ftree"
            self.b2_storage.download_backup(file_name, file_id, bucket_id, archive_path)
            restored = self.import_package(archive_path)
        restored["backup"] = {"file_name": file_name}
        return restored

    @_workspace_synchronized
    def disconnect_b2(self) -> None:
        self.b2_storage.disconnect()

    @_workspace_synchronized
    def export_gedcom(self) -> str:
        conn, repo = self._repo()
        try:
            return export_gedcom_text(
                tree_name=repo.get_tree_name(),
                persons=repo.list_persons(),
                unions=repo.list_unions(),
                relations=repo.list_parent_child(),
                unknown_parent_slots=repo.list_unknown_parent_slots(),
                sources=repo.list_sources(),
                person_sources=repo.list_person_sources(),
                gedcom_metadata=repo.list_gedcom_metadata(),
            )
        finally:
            conn.close()

    @_workspace_synchronized
    def import_gedcom(
        self, raw_bytes: bytes, *, tree_name: str | None = None
    ) -> dict[str, Any]:
        parsed = parse_gedcom_bytes(raw_bytes, override_tree_name=tree_name)
        _validate_json_nesting_depth(parsed.metadata)

        # GEDCOM parser IDs are positional (ged_ind_1, ged_fam_1, ...). They
        # must never reuse IDs retained by durable tombstones or source links.
        trash_items = self._trash_document()["items"]
        reserved_person_ids = {
            str(row["person_id"]) for row in trash_items
            if row.get("status") != "permanently_deleted" and row.get("person_id")
        }
        def retained_tombstone_payload(row: Any) -> dict[str, Any]:
            if not isinstance(row, dict):
                return {}
            payload = row.get("payload")
            if isinstance(payload, dict):
                return payload
            original = row.get("quarantine_original_entry")
            original_payload = original.get("payload") if isinstance(original, dict) else None
            return original_payload if isinstance(original_payload, dict) else {}

        def retained_rows(row: Any, key: str) -> list[Any]:
            value = retained_tombstone_payload(row).get(key)
            return value if isinstance(value, list) else []

        reserved_union_ids = {
            str(union["id"])
            for row in trash_items if isinstance(row, dict)
            and row.get("status") != "permanently_deleted"
            for union in retained_rows(row, "unions_before")
            if isinstance(union, dict) and union.get("id")
        }
        reserved_source_ids = {
            str(link["source_id"])
            for row in trash_items if isinstance(row, dict)
            and row.get("status") != "permanently_deleted"
            for link in retained_rows(row, "person_sources")
            if isinstance(link, dict) and link.get("source_id")
        }

        def allocate_import_id(reserved: set[str]) -> str:
            candidate = uuid.uuid4().hex
            while candidate in reserved:
                candidate = uuid.uuid4().hex
            reserved.add(candidate)
            return candidate

        person_ids = {row["id"]: allocate_import_id(reserved_person_ids) for row in parsed.persons}
        union_ids = {row["id"]: allocate_import_id(reserved_union_ids) for row in parsed.unions}
        source_ids = {row["id"]: allocate_import_id(reserved_source_ids) for row in parsed.sources}
        persons = [{**row, "id": person_ids[row["id"]]} for row in parsed.persons]
        unions = [{
            **row,
            "id": union_ids[row["id"]],
            "partner1_id": person_ids[row["partner1_id"]],
            "partner2_id": person_ids[row["partner2_id"]] if row.get("partner2_id") else None,
        } for row in parsed.unions]
        relations = [{
            **row,
            "child_id": person_ids[row["child_id"]],
            "parent_id": person_ids[row["parent_id"]],
            "union_id": union_ids[row["union_id"]] if row.get("union_id") else None,
        } for row in parsed.relations]
        unknown_parent_slots = [{
            **row,
            "child_id": person_ids[row["child_id"]],
            "union_id": union_ids[row["union_id"]] if row.get("union_id") else None,
        } for row in parsed.unknown_parent_slots]
        sources = [{**row, "id": source_ids[row["id"]]} for row in parsed.sources]
        person_sources = [{
            **row,
            "person_id": person_ids[row["person_id"]],
            "source_id": source_ids[row["source_id"]],
        } for row in parsed.person_sources]
        metadata = {
            **parsed.metadata,
            "person": {
                person_ids[key]: {
                    **value,
                    "citations": {
                        source_ids.get(source_id, source_id): citation
                        for source_id, citation in value.get("citations", {}).items()
                    },
                    # Preserve original family XREFs while remapping parser
                    # person IDs to the newly allocated workspace identities.
                    "relation_only_family_parents": {
                        family_xref: [
                            person_ids.get(parent_id, parent_id)
                            for parent_id in parent_ids
                        ]
                        for family_xref, parent_ids in value.get(
                            "relation_only_family_parents", {}
                        ).items()
                    },
                }
                for key, value in parsed.metadata.get("person", {}).items()
            },
            "union": {
                union_ids.get(key, key): value
                for key, value in parsed.metadata.get("union", {}).items()
            },
            "source": {
                source_ids.get(key, key): value
                for key, value in parsed.metadata.get("source", {}).items()
            },
        }

        with tempfile.TemporaryDirectory(prefix="ftree_ged_") as tmp_dir:
            tmp_ws = Path(tmp_dir) / "ws"
            tmp_db = initialize_workspace(tmp_ws, tree_name=parsed.tree_name)
            tmp_conn = connect_sqlite(tmp_db)
            try:
                tmp_repo = FamilyRepository(tmp_conn)
                for p in persons:
                    tmp_repo.create_person(
                        person_id=p["id"],
                        full_name=p["full_name"],
                        birth_name=p["birth_name"],
                        gender=p["gender"],
                        birth_date=p["birth_date"],
                        death_date=p["death_date"],
                        is_living=bool(p["is_living"]),
                        notes=p["notes"],
                    )
                for s in sources:
                    tmp_repo.create_source(
                        source_id=s["id"],
                        source_type=s["source_type"],
                        title=s["title"],
                        reference=s["reference"],
                        notes=s["notes"],
                    )
                for u in unions:
                    tmp_repo.create_union(
                        union_id=u["id"],
                        partner1_id=u["partner1_id"],
                        partner2_id=u["partner2_id"],
                        status=u["status"],
                        start_date=u["start_date"],
                        end_date=u["end_date"],
                        notes=u["notes"],
                    )
                for r in relations:
                    try:
                        tmp_repo.ensure_parent_child_cycle_free(
                            parent_id=r["parent_id"], child_id=r["child_id"]
                        )
                    except ConflictError as exc:
                        raise PackageError(
                            "A GEDCOM fájl körkörös szülő–gyermek hivatkozást tartalmaz.",
                            code="INVALID_GEDCOM_CYCLE",
                            hint="Ellenőrizd a forrásfájlban a családi kapcsolatokat, mert egy személy nem lehet saját őse.",
                        ) from exc
                    tmp_repo.upsert_parent_child(
                        child_id=r["child_id"],
                        parent_id=r["parent_id"],
                        union_id=r["union_id"],
                        relation_type=r["relation_type"],
                    )
                for slot in unknown_parent_slots:
                    tmp_repo.create_unknown_parent_slot(
                        child_id=slot["child_id"],
                        union_id=slot["union_id"],
                        relation_type=slot["relation_type"],
                    )
                for ps in person_sources:
                    tmp_repo.link_person_source(
                        person_id=ps["person_id"],
                        source_id=ps["source_id"],
                        citation_note=ps["citation_note"],
                    )
                for entity_type, entities in metadata.items():
                    for entity_id, payload in entities.items():
                        if entity_type == "dataset" and entity_id == "root" and not payload.get("extra_records"):
                            continue
                        tmp_repo.set_gedcom_metadata(entity_type, entity_id, payload)
            finally:
                tmp_conn.close()

            # GEDCOM replaces the live genealogy but remains in the same workspace:
            # keep the persistent trash/undo identity and history across the import.
            self._recover_pending_tombstones()
            for state_name in (TRASH_FILE, UNDO_FILE):
                source_state = self.workspace_dir / state_name
                if source_state.is_file() and not source_state.is_symlink():
                    shutil.copy2(source_state, tmp_ws / state_name)

            conn, repo = self._repo()
            try:
                existing_media = [p.avatar_path for p in repo.list_persons() if p.avatar_path]
            finally:
                conn.close()
            def retained_avatar_path(row: dict[str, Any]) -> str:
                payload = retained_tombstone_payload(row)
                person = payload.get("person")
                avatar_path = person.get("avatar_path") if isinstance(person, dict) else None
                if not isinstance(avatar_path, str) or not avatar_path:
                    original = row.get("quarantine_original_entry")
                    original_payload = (
                        original.get("payload") if isinstance(original, dict) else None
                    )
                    original_person = (
                        original_payload.get("person")
                        if isinstance(original_payload, dict) else None
                    )
                    avatar_path = (
                        original_person.get("avatar_path")
                        if isinstance(original_person, dict) else None
                    )
                return avatar_path if isinstance(avatar_path, str) else ""

            tombstone_media = [
                retained_avatar_path(row)
                for row in self._trash_document()["items"]
                if isinstance(row, dict)
                and row.get("status") in {"pending", "deleted", "restoring", "quarantined"}
            ]
            preserved_media = sorted({path for path in [*existing_media, *tombstone_media] if path})
            for relative in preserved_media:
                source = resolve_media_path(self.workspace_dir, relative)
                if source.is_file():
                    target = resolve_media_path(tmp_ws, relative)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, target)
            finalize_workspace(tmp_ws)
            undo_snapshot = self._make_undo_snapshot(
                "GEDCOM importálás", media_paths=preserved_media
            )
            try:
                replace_workspace(
                    self.workspace_dir, tmp_ws, preserve_undo_generation=True
                )
            except WorkspaceSwapError as exc:
                if exc.committed:
                    self._undo_stack.append(undo_snapshot)
                    if len(self._undo_stack) > MAX_UNDO_STEPS:
                        self._undo_stack.pop(0)
                raise

        self._undo_stack.append(undo_snapshot)
        if len(self._undo_stack) > MAX_UNDO_STEPS:
            self._undo_stack.pop(0)

        snapshot = self.get_tree_snapshot()
        return {
            "meta": snapshot["meta"],
            "tree": snapshot,
            "imported": {
                "person_count": len(parsed.persons),
                "union_count": len(parsed.unions),
                "relation_count": len(parsed.relations),
                "source_count": len(parsed.sources),
            },
        }

    # --- Demo Sample Family (useful for testing multiple marriages & half-siblings) ---
    @_workspace_synchronized
    def seed_sample_family(self) -> dict[str, Any]:
        """Reset workspace with a realistic Hungarian multi-marriage sample family."""
        with tempfile.TemporaryDirectory(prefix="ftree_sample_") as tmp_dir:
            staged = Path(tmp_dir) / "workspace"
            staged_db = initialize_workspace(staged, tree_name="Kovács–Nagy családfa")
            conn = connect_sqlite(staged_db)
            try:
                self._populate_sample_family(FamilyRepository(conn))
            finally:
                conn.close()
            finalize_workspace(staged)
            try:
                replace_workspace(self.workspace_dir, staged)
            except WorkspaceSwapError as exc:
                if exc.committed:
                    self.db_path = self.workspace_dir / "family.db"
                    self._undo_stack.clear()
                raise
        self.db_path = self.workspace_dir / "family.db"
        self._undo_stack.clear()
        return self.get_tree_snapshot()

    @staticmethod
    def _populate_sample_family(repo: FamilyRepository) -> None:
        nagyapa = repo.create_person(
            full_name="Kovács István",
            gender="male",
            birth_date="1942",
            death_date="2018-11",
            is_living=False,
            notes="Asztalosmester Szegeden, három unoka büszke nagyapja.",
        )
        nagyanya = repo.create_person(
            full_name="Kovács Istvánné",
            birth_name="Tóth Ilona",
            gender="female",
            birth_date="1945-04-12",
            is_living=True,
            notes="Nyugdíjas általános iskolai tanítónő.",
        )
        u_gp = repo.create_union(
            partner1_id=nagyapa.id,
            partner2_id=nagyanya.id,
            status="widowed",
            start_date="1966-08-20",
            end_date="2018-11",
            notes="Több mint 50 évig éltek boldog házasságban.",
        )

        peter = repo.create_person(
            full_name="Kovács Péter",
            gender="male",
            birth_date="1968-03-05",
            is_living=True,
            notes="Gépészmérnök, első és második házasságából is született gyermeke.",
        )
        repo.upsert_parent_child(child_id=peter.id, parent_id=nagyapa.id, union_id=u_gp.id)
        repo.upsert_parent_child(child_id=peter.id, parent_id=nagyanya.id, union_id=u_gp.id)

        anna = repo.create_person(
            full_name="Szabó Anna",
            birth_name="Szabó Anna",
            gender="female",
            birth_date="1970",
            is_living=True,
            notes="Kovács Péter első házastársa.",
        )
        u_m1 = repo.create_union(
            partner1_id=peter.id,
            partner2_id=anna.id,
            status="divorced",
            start_date="1993-06-12",
            end_date="2002",
        )
        kata = repo.create_person(
            full_name="Kovács Kata",
            gender="female",
            birth_date="1995-09-18",
            is_living=True,
            notes="Kovács Péter és Szabó Anna lánya.",
        )
        repo.upsert_parent_child(child_id=kata.id, parent_id=peter.id, union_id=u_m1.id)
        repo.upsert_parent_child(child_id=kata.id, parent_id=anna.id, union_id=u_m1.id)

        eva = repo.create_person(
            full_name="Kovácsné Nagy Éva",
            birth_name="Nagy Éva",
            gender="female",
            birth_date="1976-11",
            is_living=True,
            notes="Kovács Péter második felesége, gyógyszerész.",
        )
        u_m2 = repo.create_union(
            partner1_id=peter.id,
            partner2_id=eva.id,
            status="married",
            start_date="2005-05-14",
        )
        bence = repo.create_person(
            full_name="Kovács Bence",
            gender="male",
            birth_date="2007-02-23",
            is_living=True,
            notes="Kovács Péter és Nagy Éva fia (Kata féltestvére).",
        )
        repo.upsert_parent_child(child_id=bence.id, parent_id=peter.id, union_id=u_m2.id)
        repo.upsert_parent_child(child_id=bence.id, parent_id=eva.id, union_id=u_m2.id)

    # --- Internal Helpers ---
    def _validate_person_payload(
        self, payload: dict[str, Any], *, partial: bool
    ) -> dict[str, Any]:
        cleaned: dict[str, Any] = {}
        if not partial or "full_name" in payload:
            cleaned["full_name"] = validate_required_name(
                payload.get("full_name"), "Teljes név"
            )
        if not partial or "birth_name" in payload:
            cleaned["birth_name"] = normalize_text(
                payload.get("birth_name"), max_length=200, field_label="Születési név"
            )
        if not partial or "gender" in payload:
            cleaned["gender"] = validate_gender(payload.get("gender"))
        if not partial or "birth_date" in payload:
            cleaned["birth_date"] = normalize_partial_date(
                payload.get("birth_date"), field_label="Születési dátum"
            )
        if not partial or "death_date" in payload:
            cleaned["death_date"] = normalize_partial_date(
                payload.get("death_date"), field_label="Halálozási dátum"
            )
        if not partial or "is_living" in payload:
            default_living = not bool(cleaned.get("death_date"))
            cleaned["is_living"] = parse_bool_flag(
                payload.get("is_living"), default=default_living
            )
        if not partial or "notes" in payload:
            cleaned["notes"] = normalize_text(
                payload.get("notes"), max_length=5000, field_label="Megjegyzés"
            )

        if not partial:
            validate_date_order(
                cleaned["birth_date"],
                cleaned["death_date"],
                earlier_label="Születési dátum",
                later_label="Halálozási dátum",
            )
            if cleaned.get("death_date"):
                if "is_living" in payload and cleaned.get("is_living") is True:
                    raise ValidationError("Élő személyhez nem adható meg halálozási dátum.")
                cleaned["is_living"] = False

        return cleaned
