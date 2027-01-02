"""Comprehensive unit and HTTP integration tests for the family tree backend."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from types import ModuleType, SimpleNamespace
from unittest import mock
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

import backend.db as db_module
from backend.gedcom import parse_gedcom_bytes
from backend.db import CURRENT_SCHEMA_VERSION, connect_sqlite, ensure_schema, get_schema_version
from backend.cloud_storage import BackblazeB2Client
from backend.media import MAX_UPLOAD_BYTES
from backend.models import (
    ConflictError,
    NotFoundError,
    PackageError,
    ValidationError,
    WorkspaceRecoveryError,
    WorkspaceSwapError,
)
from backend.package import export_ftree_package, finalize_workspace, import_ftree_package
from backend.repository import FamilyRepository
from backend.server import FamilyTreeHTTPServer, FamilyTreeRequestHandler
from backend.service import MAX_UNDO_STEPS, FamilyTreeService
from backend.validators import normalize_partial_date, validate_date_order
from backend.version import BACKEND_VERSION
import backend.workspace as workspace_ops

# Minimal valid 1x1 RGBA PNG binaries with distinct pixel colors
TINY_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d4944415478da63f8cfc0f01f00050001ff56c72f0d0000000049454e44ae426082"
)

TINY_PNG_ALT = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d4944415478da6360f8cff01f00040101ffaeb555f50000000049454e44ae426082"
)

GEDCOM_HEADER = (
    "0 HEAD\n"
    "1 SOUR Test\n"
    "1 GEDC\n"
    "2 VERS 5.5.1\n"
    "2 FORM LINEAGE-LINKED\n"
    "1 CHAR UTF-8\n"
)


def _run_crash_subprocess(command: list[str], *, cwd: Path) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(command, cwd=cwd, check=False, timeout=30)
    except subprocess.TimeoutExpired as exc:
        raise AssertionError(
            f"Crash-injection subprocess exceeded the 30-second timeout: {command!r}"
        ) from exc


def fake_keyring_module() -> ModuleType:
    module = ModuleType("keyring")
    module.secrets = {}
    module.get_keyring = lambda: SimpleNamespace(priority=1)
    module.get_password = lambda service, username: module.secrets.get((service, username))
    module.set_password = lambda service, username, password: module.secrets.__setitem__(
        (service, username), password
    )
    module.delete_password = lambda service, username: module.secrets.pop((service, username))
    module.errors = SimpleNamespace(PasswordDeleteError=KeyError)
    return module


class PartialDateTests(unittest.TestCase):
    def test_accepts_partial_and_hungarian_dates(self) -> None:
        self.assertEqual(normalize_partial_date(""), "")
        self.assertEqual(normalize_partial_date("1954"), "1954")
        self.assertEqual(normalize_partial_date("1954."), "1954")
        self.assertEqual(normalize_partial_date("1954-06"), "1954-06")
        self.assertEqual(normalize_partial_date("1954. 06."), "1954-06")
        self.assertEqual(normalize_partial_date("1954-06-15"), "1954-06-15")
        self.assertEqual(normalize_partial_date("1954. 06. 15."), "1954-06-15")
        self.assertEqual(normalize_partial_date("1954. 6. 5."), "1954-06-05")
        self.assertEqual(normalize_partial_date("kb. 1920"), "~1920")
        self.assertEqual(normalize_partial_date("kb.1920"), "~1920")
        self.assertEqual(normalize_partial_date("~1920"), "~1920")
        self.assertEqual(normalize_partial_date("~1920-05"), "~1920-05")

    def test_rejects_invalid_dates(self) -> None:
        for bad in ("1999-13-01", "1954-00", "1954-06-31", "2021-02-29", "0000", "~", "nem dátum"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValidationError):
                    normalize_partial_date(bad)

    def test_chronological_order_validation(self) -> None:
        # Compatible partial dates must pass
        validate_date_order("1980", "1980-05", earlier_label="Születési dátum", later_label="Halálozási dátum")
        validate_date_order("~1920", "1995-03-10", earlier_label="Születési dátum", later_label="Halálozási dátum")
        # Impossible chronological order must fail
        with self.assertRaises(ValidationError) as ctx:
            validate_date_order("1990", "1985", earlier_label="Születési dátum", later_label="Halálozási dátum")
        self.assertIn("nem lehet korábbi", ctx.exception.message)


class SQLiteConnectionTests(unittest.TestCase):
    def test_process_lock_remains_held_until_last_overlapping_operation_exits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir) / "workspace"
            FamilyTreeService(root)
            attempted = Path(tmp_dir) / "attempted"
            acquired = Path(tmp_dir) / "acquired"
            repo_root = Path(__file__).resolve().parents[2]
            script = """
import sys
from pathlib import Path
from backend.workspace import workspace_operation
root, attempted, acquired = map(Path, sys.argv[1:])
attempted.write_text("started", encoding="utf-8")
with workspace_operation(root):
    acquired.write_text("acquired", encoding="utf-8")
"""
            first = workspace_ops.workspace_operation(root)
            second = workspace_ops.workspace_operation(root)
            first.__enter__()
            second.__enter__()
            child = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    script,
                    str(root),
                    str(attempted),
                    str(acquired),
                ],
                cwd=repo_root,
            )
            first_active = True
            second_active = True
            try:
                deadline = time.monotonic() + 5
                while not attempted.exists() and child.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(attempted.is_file())
                time.sleep(0.1)
                self.assertFalse(acquired.exists())

                first.__exit__(None, None, None)
                first_active = False
                time.sleep(0.1)
                self.assertFalse(acquired.exists())

                second.__exit__(None, None, None)
                second_active = False
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)
                    self.fail("child process did not acquire the released workspace lock")
                self.assertEqual(child.returncode, 0)
                self.assertTrue(acquired.is_file())
            finally:
                if second_active:
                    second.__exit__(None, None, None)
                if first_active:
                    first.__exit__(None, None, None)
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=5)

    def test_connect_closes_connection_and_preserves_configuration_error(self) -> None:
        class CloseRaisesConnection(db_module._TrackedConnection):
            def close(self) -> None:
                super().close()
                raise OSError("simulated close failure")

        original_connect = sqlite3.connect
        conn = original_connect(":memory:", factory=CloseRaisesConnection)
        configure_error = sqlite3.OperationalError("simulated configuration failure")
        with tempfile.TemporaryDirectory() as tmp_dir:
            with mock.patch.object(db_module.sqlite3, "connect", return_value=conn), mock.patch.object(
                db_module, "configure_connection", side_effect=configure_error
            ):
                with self.assertRaisesRegex(
                    sqlite3.OperationalError, "simulated configuration failure"
                ):
                    connect_sqlite(Path(tmp_dir) / "broken.db")

        with self.assertRaises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1;")

    def test_workspace_lock_file_closes_when_initialization_fails(self) -> None:
        root = Path(tempfile.mkdtemp())
        try:
            handle = (root / ".workspace.lock").open("a+b")
            with mock.patch.object(Path, "open", return_value=handle), mock.patch.object(
                workspace_ops.os, "fsync", side_effect=OSError("injected fsync failure")
            ):
                with self.assertRaisesRegex(OSError, "injected fsync failure"):
                    workspace_ops._acquire_process_lock(root)
            self.assertTrue(handle.closed)
        finally:
            import shutil

            shutil.rmtree(root)

    def test_sqlite_backup_closes_source_when_destination_open_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            source = Path(tmp_dir) / "source.db"
            destination = Path(tmp_dir) / "backup.db"
            original_connect = sqlite3.connect
            opened: list[sqlite3.Connection] = []

            def connect(path: str, **kwargs):
                if opened:
                    raise sqlite3.OperationalError("injected destination open failure")
                connection = original_connect(path, **kwargs)
                opened.append(connection)
                return connection

            with mock.patch.object(workspace_ops.sqlite3, "connect", side_effect=connect):
                with self.assertRaisesRegex(
                    sqlite3.OperationalError, "destination open failure"
                ):
                    workspace_ops._backup_sqlite(source, destination)
            with self.assertRaises(sqlite3.ProgrammingError):
                opened[0].execute("SELECT 1;")

    @unittest.skipUnless(os.name == "nt", "Windows file-sharing semantics only")
    def test_windows_open_wal_sidecar_blocks_workspace_preflight(self) -> None:
            with tempfile.TemporaryDirectory() as tmp_dir:
                root = Path(tmp_dir)
                db_path = root / "family.db"
                connection = sqlite3.connect(db_path)
                try:
                    connection.execute("PRAGMA journal_mode=WAL;")
                    connection.execute("CREATE TABLE sample (value TEXT);")
                    connection.commit()
                    sidecars = (root / "family.db-wal", root / "family.db-shm")
                    self.assertTrue(any(path.is_file() for path in sidecars))
                    with self.assertRaises(sqlite3.OperationalError):
                        workspace_ops._assert_windows_sqlite_files_unlocked(root)
                finally:
                    connection.close()


class SchemaAndServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name) / "ws"
        self.service = FamilyTreeService(self.workspace)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _parent_child_pairs(
        self, service: FamilyTreeService | None = None
    ) -> set[tuple[str, str]]:
        db_service = service or self.service
        conn = connect_sqlite(db_service.db_path)
        try:
            rows = conn.execute("SELECT child_id, parent_id FROM parent_child;").fetchall()
            return {(str(row["child_id"]), str(row["parent_id"])) for row in rows}
        finally:
            conn.close()

    def test_person_delete_persists_tombstone_and_restores_relationships(self) -> None:
        parent = self.service.create_person({"full_name": "Lomtárba kerülő szülő"})
        partner = self.service.create_person({"full_name": "Megmaradó partner"})
        child = self.service.create_person({"full_name": "Megmaradó gyermek"})
        union = self.service.create_union({
            "partner1_id": parent["id"],
            "partner2_id": partner["id"],
            "status": "married",
        })
        relation = self.service.add_parent_child({
            "child_id": child["id"],
            "parent_id": parent["id"],
            "union_id": union["id"],
            "relation_type": "biological",
        })

        deleted = self.service.delete_person(parent["id"])
        self.assertEqual(deleted["deleted"]["id"], parent["id"])
        self.assertNotIn(parent["id"], {row["id"] for row in self.service.get_tree_snapshot()["persons"]})
        items = self.service.list_trash()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["person_id"], parent["id"])
        self.assertEqual(items[0]["status"], "deleted")

        # The sidecar, not the process-local undo stack, is the source of truth.
        restarted = FamilyTreeService(self.workspace)
        persisted = restarted.list_trash()
        self.assertEqual(persisted[0]["trash_item_id"], items[0]["trash_item_id"])
        restored = restarted.restore_person_from_trash(items[0]["trash_item_id"])
        self.assertEqual(restored["restored_person_id"], parent["id"])

        snapshot = restarted.get_tree_snapshot()
        self.assertIn(parent["id"], {row["id"] for row in snapshot["persons"]})
        restored_union = next(row for row in snapshot["unions"] if row["id"] == union["id"])
        self.assertEqual(restored_union["partner1_id"], parent["id"])
        self.assertEqual(restored_union["partner2_id"], partner["id"])
        restored_relation = next(
            row for row in snapshot["parent_child"]
            if row["child_id"] == child["id"] and row["parent_id"] == parent["id"]
        )
        self.assertEqual(restored_relation["union_id"], relation["union_id"])
        self.assertEqual(restarted.list_trash(), [])

    def test_permanent_tombstone_purge_invalidates_undo_and_scrubs_payload(self) -> None:
        person = self.service.create_person({"full_name": "Véglegesen törlendő személy"})
        deleted = self.service.delete_person(person["id"])
        snapshot = self.service.get_trash_snapshot()
        before_generation = self.service._trash_document()["revision"]
        result = self.service.permanently_delete_trash_item(deleted["trash_item_id"], snapshot["revision"])
        self.assertEqual(result["purged"], [deleted["trash_item_id"]])
        marker = next(row for row in self.service._trash_document()["items"] if row["trash_item_id"] == deleted["trash_item_id"])
        self.assertEqual(marker["status"], "permanently_deleted")
        self.assertNotIn("payload", marker)
        self.assertGreater(self.service._trash_document()["revision"], before_generation)
        self.assertEqual(self.service.list_trash(), [])

    def test_interrupted_purge_is_completed_on_service_restart(self) -> None:
        person = self.service.create_person({"full_name": "Megszakított végleges törlés"})
        deleted = self.service.delete_person(person["id"])
        current = self.service._trash_document()
        generation = self.service._advance_undo_generation()
        marked = [{**row, "status": "purging", "purge_started_at": "2027-01-02T00:00:00Z", "purge_generation": generation} if row["trash_item_id"] == deleted["trash_item_id"] else row for row in current["items"]]
        self.service._write_trash_items(current, marked)
        restarted = FamilyTreeService(self.workspace)
        marker = next(row for row in restarted._trash_document()["items"] if row["trash_item_id"] == deleted["trash_item_id"])
        self.assertEqual(marker["status"], "permanently_deleted")
        self.assertNotIn("payload", marker)

    def test_interrupted_tombstone_finalize_recovers_restore_payload(self) -> None:
        person = self.service.create_person({"full_name": "Megszakított törlés"})
        partner = self.service.create_person({"full_name": "Túlélő partner"})
        union = self.service.create_union({
            "partner1_id": person["id"],
            "partner2_id": partner["id"],
            "status": "married",
        })
        original_write = self.service._write_trash_items
        calls = 0

        def fail_after_database_delete(current, items):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("simulated sidecar finalize failure")
            return original_write(current, items)

        with mock.patch.object(self.service, "_write_trash_items", side_effect=fail_after_database_delete):
            with self.assertRaises(OSError):
                self.service.delete_person(person["id"])

        restarted = FamilyTreeService(self.workspace)
        items = restarted.list_trash()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["status"], "deleted")
        restored = restarted.restore_person_from_trash(items[0]["trash_item_id"])
        self.assertEqual(restored["restored_person_id"], person["id"])
        restored_union = next(row for row in restarted.get_tree_snapshot()["unions"] if row["id"] == union["id"])
        self.assertEqual(restored_union["partner1_id"], person["id"])

    def test_interrupted_restore_is_reconciled_before_person_edit(self) -> None:
        person = self.service.create_person({"full_name": "Visszaállított személy"})
        deleted = self.service.delete_person(person["id"])
        original_write = self.service._write_trash_items

        def fail_only_restore_finalization(current, items):
            target = next(
                row for row in items
                if row["trash_item_id"] == deleted["trash_item_id"]
            )
            if target.get("status") == "restored":
                raise OSError("simulated restore finalize failure")
            return original_write(current, items)

        with mock.patch.object(
            self.service,
            "_write_trash_items",
            side_effect=fail_only_restore_finalization,
        ):
            with self.assertRaises(OSError):
                self.service.restore_person_from_trash(deleted["trash_item_id"])

            trash_document = json.loads((self.workspace / "trash.json").read_text(encoding="utf-8"))
            tombstone = next(
                row for row in trash_document["items"]
                if row["trash_item_id"] == deleted["trash_item_id"]
            )
            self.assertEqual(tombstone["status"], "restoring")

            # list_persons triggers recovery, so inspect the committed SQLite
            # row directly while the sidecar-finalization failure is injected.
            conn = connect_sqlite(self.service.db_path)
            try:
                restored_row = conn.execute(
                    "SELECT id, full_name FROM persons WHERE id = ?;",
                    (person["id"],),
                ).fetchone()
            finally:
                conn.close()
            self.assertIsNotNone(restored_row)
            self.assertEqual(restored_row["full_name"], person["full_name"])

        # The next normal service operation must reconcile the durable marker.
        updated = self.service.update_person(person["id"], {"full_name": "Új név"})
        restarted = FamilyTreeService(self.workspace)
        self.assertEqual(restarted.list_trash(), [])
        self.assertEqual(restarted.delete_person(person["id"])["deleted"], updated)

    def test_undo_generation_barrier_invalidates_stale_snapshots_across_service_instances(self) -> None:
        person = self.service.create_person({"full_name": "Végleges törlés előtti személy"})
        stale_snapshot = self.service._make_undo_snapshot("pre-purge snapshot")
        self.service._commit_undo(stale_snapshot)
        deleted = self.service.delete_person(person["id"])

        # A separate service instance advances the durable generation. The
        # original instance deliberately retains its stale in-memory stack.
        other_instance = FamilyTreeService(self.workspace)
        self.assertEqual(other_instance._advance_undo_generation(), 1)
        self.assertEqual(other_instance._undo_stack, [])

        with self.assertRaisesRegex(ValidationError, "érvényét vesztette"):
            self.service.undo_last_action()
        self.assertEqual(self.service._undo_stack, [])
        self.assertNotIn(
            person["id"],
            {row["id"] for row in self.service.get_tree_snapshot()["persons"]},
        )
        self.assertEqual(
            [item["trash_item_id"] for item in self.service.list_trash()],
            [deleted["trash_item_id"]],
        )
        from backend.workspace_state import read_state_file
        self.assertEqual(read_state_file(self.workspace, "undo")["undo_generation"], 1)

    def test_tombstone_restore_refuses_to_overwrite_changed_union(self) -> None:
        person = self.service.create_person({"full_name": "Törölt partner"})
        partner = self.service.create_person({"full_name": "Megmaradó partner"})
        union = self.service.create_union({
            "partner1_id": person["id"],
            "partner2_id": partner["id"],
            "status": "married",
        })
        deleted = self.service.delete_person(person["id"])
        self.service.update_union(union["id"], {"status": "separated"})
        with self.assertRaises(ConflictError) as ctx:
            self.service.restore_person_from_trash(deleted["trash_item_id"])
        self.assertEqual(ctx.exception.code, "RESTORE_UNION_CONFLICT")
        self.assertNotIn(
            person["id"],
            {row["id"] for row in self.service.get_tree_snapshot()["persons"]},
        )

    def test_gedcom_import_preserves_existing_trash_sidecar(self) -> None:
        person = self.service.create_person({"full_name": "GEDCOM előtt törölt személy"})
        deleted = self.service.delete_person(person["id"])
        raw = (
            GEDCOM_HEADER
            + "0 @I1@ INDI\n1 NAME Importált /Személy/\n"
            + "0 TRLR\n"
        ).encode("utf-8")
        self.service.import_gedcom(raw)
        items = self.service.list_trash()
        self.assertEqual([row["trash_item_id"] for row in items], [deleted["trash_item_id"]])
        self.assertEqual(self.service.restore_person_from_trash(deleted["trash_item_id"])["restored_person_id"], person["id"])

    def test_foreign_keys_and_schema_version(self) -> None:
        conn = connect_sqlite(self.workspace / "family.db")
        try:
            fk = conn.execute("PRAGMA foreign_keys;").fetchone()[0]
            self.assertEqual(fk, 1)
            self.assertEqual(get_schema_version(conn), CURRENT_SCHEMA_VERSION)
            self.assertEqual(ensure_schema(conn), CURRENT_SCHEMA_VERSION)
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO parent_child (child_id, parent_id, relation_type, created_at) VALUES ('x', 'y', 'biological', '2026-01-01T00:00:00Z');"
                )
        finally:
            conn.close()

    def test_hungarian_validation_and_chronology_rules(self) -> None:
        with self.assertRaises(ValidationError) as empty_ctx:
            self.service.create_person({"full_name": "   "})
        self.assertIn("kötelező", empty_ctx.exception.message)

        with self.assertRaises(ValidationError) as order_ctx:
            self.service.create_person(
                {"full_name": "Időutazó Béla", "birth_date": "1980", "death_date": "1975"}
            )
        self.assertIn("nem lehet korábbi", order_ctx.exception.message)

        with self.assertRaises(ValidationError) as living_ctx:
            self.service.create_person(
                {"full_name": "Ellentmondás Ádám", "birth_date": "1950", "death_date": "2020", "is_living": True}
            )
        self.assertIn("Élő személyhez", living_ctx.exception.message)

        p1 = self.service.create_person({"full_name": "Teszt Béla", "birth_date": "1960"})
        with self.assertRaises(ValidationError):
            self.service.update_person(p1["id"], {"death_date": "1959"})

        with self.assertRaises(NotFoundError) as nf_ctx:
            self.service.get_person_bundle("nem-letezo-id")
        self.assertIn("nem található", nf_ctx.exception.message)

        p2 = self.service.create_person({"full_name": "Teszt Anna", "birth_date": "1962"})
        with self.assertRaises(ValidationError):
            self.service.create_union(
                {
                    "partner1_id": p1["id"],
                    "partner2_id": p2["id"],
                    "start_date": "2005",
                    "end_date": "2001",
                }
            )

        u = self.service.create_union(
            {"partner1_id": p1["id"], "partner2_id": p2["id"], "start_date": "1985"}
        )
        with self.assertRaises(ValidationError):
            self.service.update_union(u["id"], {"end_date": "1980"})

    def test_multi_marriage_and_half_siblings(self) -> None:
        snap = self.service.seed_sample_family()
        self.assertEqual(snap["meta"]["person_count"], 7)
        self.assertEqual(snap["meta"]["union_count"], 3)

        persons_by_name = {p["full_name"]: p for p in snap["persons"]}
        kata_bundle = self.service.get_person_bundle(persons_by_name["Kovács Kata"]["id"])
        self.assertEqual(len(kata_bundle["parents"]), 2)
        self.assertEqual(len(kata_bundle["siblings"]), 1)
        self.assertEqual(kata_bundle["siblings"][0]["person"]["full_name"], "Kovács Bence")
        self.assertEqual(kata_bundle["siblings"][0]["sibling_type"], "half")

        peter_bundle = self.service.get_person_bundle(persons_by_name["Kovács Péter"]["id"])
        self.assertEqual(len(peter_bundle["unions"]), 2)
        statuses = {u["status"] for u in peter_bundle["unions"]}
        self.assertEqual(statuses, {"divorced", "married"})

    def test_parent_child_cycles_and_multiple_parents(self) -> None:
        parent = self.service.create_person({"full_name": "Első szülő"})
        child = self.service.create_person({"full_name": "Gyermek"})
        grandchild = self.service.create_person({"full_name": "Unoka"})
        second_parent = self.service.create_person({"full_name": "Második szülő"})

        self.service.add_parent_child({"parent_id": parent["id"], "child_id": child["id"]})
        expected = {(child["id"], parent["id"])}
        self.assertEqual(self._parent_child_pairs(), expected)

        with self.assertRaises(ValidationError):
            self.service.add_parent_child({"parent_id": child["id"], "child_id": child["id"]})
        self.assertEqual(self._parent_child_pairs(), expected)

        with self.assertRaises(ConflictError):
            self.service.add_parent_child({"parent_id": child["id"], "child_id": parent["id"]})
        self.assertEqual(self._parent_child_pairs(), expected)

        self.service.add_parent_child(
            {"parent_id": child["id"], "child_id": grandchild["id"]}
        )
        expected.add((grandchild["id"], child["id"]))
        with self.assertRaises(ConflictError):
            self.service.add_parent_child(
                {"parent_id": grandchild["id"], "child_id": parent["id"]}
            )
        self.assertEqual(self._parent_child_pairs(), expected)

        self.service.add_parent_child(
            {"parent_id": second_parent["id"], "child_id": grandchild["id"]}
        )
        expected.add((grandchild["id"], second_parent["id"]))
        self.assertEqual(self._parent_child_pairs(), expected)

    def test_quick_add_and_union_relations_keep_distinct_semantics(self) -> None:
        first_parent = self.service.create_person({"full_name": "Union első"})
        second_parent = self.service.create_person({"full_name": "Union második"})
        union = self.service.create_union(
            {"partner1_id": first_parent["id"], "partner2_id": second_parent["id"]}
        )
        self.assertEqual(self._parent_child_pairs(), set())

        child_result = self.service.quick_add_child(
            first_parent["id"],
            {"full_name": "Közös gyermek", "union_id": union["id"]},
        )
        child_id = child_result["person"]["id"]
        expected = {
            (child_id, first_parent["id"]),
            (child_id, second_parent["id"]),
        }
        self.assertEqual(self._parent_child_pairs(), expected)

        parent_result = self.service.quick_add_parent(
            child_id, {"full_name": "Gyorsan hozzáadott szülő"}
        )
        expected.add((child_id, parent_result["person"]["id"]))
        null_union_parent = self.service.quick_add_parent(
            child_id,
            {"full_name": "Null unionos szülő", "union_id": None},
        )
        expected.add((child_id, null_union_parent["person"]["id"]))
        self.assertEqual(self._parent_child_pairs(), expected)

        partner_result = self.service.quick_add_partner(
            first_parent["id"],
            {"full_name": "Új partner", "status": "partner"},
        )
        self.assertEqual(self._parent_child_pairs(), expected)
        self.assertEqual(
            {item["id"] for item in self.service.get_tree_snapshot()["unions"]},
            {union["id"], partner_result["union"]["id"]},
        )

    def test_quick_add_parent_rejects_union_id_without_partial_changes(self) -> None:
        child = self.service.create_person({"full_name": "Célgyermek"})
        first_partner = self.service.create_person({"full_name": "Union első tag"})
        second_partner = self.service.create_person({"full_name": "Union második tag"})
        union = self.service.create_union(
            {
                "partner1_id": first_partner["id"],
                "partner2_id": second_partner["id"],
            }
        )
        conn = connect_sqlite(self.service.db_path)
        try:
            person_count_before = int(
                conn.execute("SELECT COUNT(*) FROM persons;").fetchone()[0]
            )
        finally:
            conn.close()
        relations_before = self._parent_child_pairs()
        undo_count_before = len(self.service._undo_stack)

        for union_id in ("missing-union", union["id"], ""):
            with self.subTest(union_id=union_id):
                with self.assertRaises(ValidationError):
                    self.service.quick_add_parent(
                        child["id"],
                        {
                            "full_name": f"Elutasított szülő {union_id}",
                            "union_id": union_id,
                        },
                    )

                conn = connect_sqlite(self.service.db_path)
                try:
                    self.assertEqual(
                        conn.execute("SELECT COUNT(*) FROM persons;").fetchone()[0],
                        person_count_before,
                    )
                finally:
                    conn.close()
                self.assertEqual(self._parent_child_pairs(), relations_before)
                self.assertEqual(len(self.service._undo_stack), undo_count_before)

    def test_quick_add_child_checks_and_selects_union_members(self) -> None:
        shared_parent = self.service.create_person({"full_name": "Több unionos szülő"})
        first_partner = self.service.create_person({"full_name": "Első partner"})
        second_partner = self.service.create_person({"full_name": "Második partner"})
        outsider = self.service.create_person({"full_name": "Nem tag"})
        first_union = self.service.create_union(
            {
                "partner1_id": shared_parent["id"],
                "partner2_id": first_partner["id"],
            }
        )
        second_union = self.service.create_union(
            {
                "partner1_id": shared_parent["id"],
                "partner2_id": second_partner["id"],
            }
        )
        conn = connect_sqlite(self.service.db_path)
        try:
            person_count_before = int(
                conn.execute("SELECT COUNT(*) FROM persons;").fetchone()[0]
            )
        finally:
            conn.close()

        with self.assertRaises(ValidationError):
            self.service.quick_add_child(
                outsider["id"],
                {"full_name": "Elutasított gyermek", "union_id": second_union["id"]},
            )
        conn = connect_sqlite(self.service.db_path)
        try:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM persons;").fetchone()[0],
                person_count_before,
            )
        finally:
            conn.close()
        self.assertEqual(self._parent_child_pairs(), set())

        result = self.service.quick_add_child(
            shared_parent["id"],
            {"full_name": "Második union gyermeke", "union_id": second_union["id"]},
        )
        child_id = result["person"]["id"]
        self.assertEqual(
            {(relation["parent_id"], relation["union_id"]) for relation in result["relations"]},
            {
                (shared_parent["id"], second_union["id"]),
                (second_partner["id"], second_union["id"]),
            },
        )
        self.assertNotIn(first_partner["id"], {r["parent_id"] for r in result["relations"]})
        self.assertNotEqual(first_union["id"], second_union["id"])
        self.assertEqual(
            self._parent_child_pairs(),
            {(child_id, shared_parent["id"]), (child_id, second_partner["id"])},
        )

    def test_concurrent_parent_child_additions_cannot_create_cycle(self) -> None:
        first = self.service.create_person({"full_name": "Versenyző első"})
        second = self.service.create_person({"full_name": "Versenyző második"})
        other_service = FamilyTreeService(self.workspace)

        first_checked = threading.Event()
        release_first = threading.Event()
        second_started = threading.Event()
        second_checked = threading.Event()
        outcomes: dict[str, Exception | None] = {}
        first_guard_calls = 0
        original_guard = FamilyRepository.ensure_parent_child_cycle_free

        def gated_guard(
            repo: FamilyRepository, *, parent_id: str, child_id: str
        ) -> None:
            nonlocal first_guard_calls
            current_thread = threading.current_thread().name
            if current_thread == "cycle-first" and first_guard_calls == 0:
                first_guard_calls += 1
                original_guard(repo, parent_id=parent_id, child_id=child_id)
                first_checked.set()
                if not release_first.wait(timeout=5):
                    raise TimeoutError("Timed out waiting to release the first relation.")
                return
            if current_thread == "cycle-second":
                second_checked.set()
            original_guard(repo, parent_id=parent_id, child_id=child_id)

        def add_relation(
            label: str,
            service: FamilyTreeService,
            parent_id: str,
            child_id: str,
            started: threading.Event | None = None,
        ) -> None:
            if started is not None:
                started.set()
            try:
                service.add_parent_child(
                    {"parent_id": parent_id, "child_id": child_id}
                )
            except Exception as exc:
                outcomes[label] = exc
            else:
                outcomes[label] = None

        first_thread = threading.Thread(
            target=add_relation,
            args=("first", self.service, first["id"], second["id"]),
            name="cycle-first",
        )
        second_thread = threading.Thread(
            target=add_relation,
            args=("second", other_service, second["id"], first["id"], second_started),
            name="cycle-second",
        )
        with mock.patch.object(
            FamilyRepository, "ensure_parent_child_cycle_free", gated_guard
        ):
            first_thread.start()
            try:
                self.assertTrue(first_checked.wait(timeout=5))
                second_thread.start()
                self.assertTrue(second_started.wait(timeout=5))
                self.assertFalse(
                    second_checked.wait(timeout=0.25),
                    "The second request reached cycle validation while the first held the write lock.",
                )
            finally:
                release_first.set()
                first_thread.join(timeout=10)
                if second_thread.ident is not None:
                    second_thread.join(timeout=10)

        self.assertFalse(first_thread.is_alive())
        self.assertFalse(second_thread.is_alive())
        self.assertIsNone(outcomes["first"])
        self.assertIsInstance(outcomes["second"], ConflictError)
        self.assertEqual(
            self._parent_child_pairs(),
            {(second["id"], first["id"])},
        )

    def test_media_validation_replacement_and_undo_cleanup(self) -> None:
        p = self.service.create_person({"full_name": "Kép Teszt", "birth_date": "1985"})
        initial_undo = self.service.get_tree_snapshot()["undo"]["steps_available"]

        with self.assertRaises(ValidationError) as empty_img:
            self.service.upload_person_avatar(p["id"], b"")
        self.assertIn("Üres képfájl", empty_img.exception.message)

        with self.assertRaises(ValidationError) as bad_img:
            self.service.upload_person_avatar(p["id"], b"not-a-valid-image-payload")
        self.assertEqual(bad_img.exception.code, "INVALID_IMAGE")
        self.assertEqual(
            bad_img.exception.message,
            "A feltöltött képfájl sérült, hibás vagy nem támogatott formátumú.",
        )

        with self.assertRaises(ValidationError) as big_img:
            self.service.upload_person_avatar(p["id"], b"x" * (MAX_UPLOAD_BYTES + 1))
        self.assertIn("10 MB", big_img.exception.message)

        # Invalid uploads must not create phantom undo entries
        self.assertEqual(self.service.get_tree_snapshot()["undo"]["steps_available"], initial_undo)

        # Valid upload then replacement deletes old file
        up1 = self.service.upload_person_avatar(p["id"], TINY_PNG)
        path1 = up1["person"]["avatar_path"]
        self.assertTrue((self.workspace / path1).is_file())

        up2 = self.service.upload_person_avatar(p["id"], TINY_PNG_ALT)
        path2 = up2["person"]["avatar_path"]
        self.assertNotEqual(path1, path2)
        self.assertFalse((self.workspace / path1).exists())
        self.assertTrue((self.workspace / path2).is_file())

        # Undoing replacement restores old avatar and removes the undone upload
        undo_res = self.service.undo_last_action()
        self.assertIn("Visszavonva:", undo_res["message"])
        self.assertTrue((self.workspace / path1).is_file())
        self.assertFalse((self.workspace / path2).exists())

        # Removing avatar deletes file
        self.service.remove_person_avatar(p["id"])
        self.assertFalse((self.workspace / path1).exists())

    def test_shared_avatar_paths_are_normalized_before_unlink(self) -> None:
        first = self.service.create_person({"full_name": "Első portré"})
        second = self.service.create_person({"full_name": "Második portré"})
        uploaded = self.service.upload_person_avatar(first["id"], TINY_PNG)
        avatar_path = uploaded["person"]["avatar_path"]

        conn = connect_sqlite(self.workspace / "family.db")
        try:
            conn.execute(
                "UPDATE persons SET avatar_path = ? WHERE id = ?;",
                ("/" + avatar_path, second["id"]),
            )
            conn.commit()
        finally:
            conn.close()

        self.service.remove_person_avatar(first["id"])
        self.assertTrue((self.workspace / avatar_path).is_file())

    def test_gedcom_import_preserves_quarantined_portrait_and_malformed_id_lists(self) -> None:
        person = self.service.create_person({"full_name": "Karantén portré"})
        uploaded = self.service.upload_person_avatar(person["id"], TINY_PNG)
        avatar_path = uploaded["person"]["avatar_path"]
        self.service.delete_person(person["id"])

        trash_path = self.workspace / "trash.json"
        document = json.loads(trash_path.read_text(encoding="utf-8"))
        item = next(row for row in document["items"] if row["person_id"] == person["id"])
        original = json.loads(json.dumps(item))
        item["status"] = "quarantined"
        item["quarantine_previous_status"] = "deleted"
        item["quarantine_reason"] = "test malformed retained fields"
        item["quarantine_at"] = "2027-01-01T00:00:00Z"
        item["quarantine_original_entry"] = original
        item["payload"]["person"]["avatar_path"] = None
        item["payload"]["unions_before"] = None
        item["payload"]["person_sources"] = None
        trash_path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")

        raw = (
            GEDCOM_HEADER
            + "0 @I1@ INDI\n1 NAME Új /Személy/\n"
            + "0 TRLR\n"
        ).encode("utf-8")
        self.service.import_gedcom(raw)
        self.assertTrue((self.workspace / avatar_path).is_file())

    def test_export_rejects_unsafe_quarantined_portrait_reference(self) -> None:
        person = self.service.create_person({"full_name": "Hibás portréútvonal"})
        self.service.delete_person(person["id"])
        trash_path = self.workspace / "trash.json"
        document = json.loads(trash_path.read_text(encoding="utf-8"))
        item = next(row for row in document["items"] if row["person_id"] == person["id"])
        item["status"] = "quarantined"
        item["quarantine_reason"] = "unsafe media path"
        item["quarantine_at"] = "2027-01-01T00:00:00Z"
        item["payload"]["person"]["avatar_path"] = "media/../outside.png"
        trash_path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")

        with self.assertRaises(PackageError) as raised:
            export_ftree_package(self.workspace, Path(self.tmp.name) / "unsafe.ftree")
        self.assertEqual(raised.exception.code, "MISSING_TOMBSTONE_MEDIA")

    def test_package_export_excludes_orphans_and_overwrites_atomically(self) -> None:
        p = self.service.create_person({"full_name": "Teszt Elek", "birth_date": "1980"})
        upload_res = self.service.upload_person_avatar(p["id"], TINY_PNG)
        avatar_rel = upload_res["person"]["avatar_path"]
        self.assertTrue((self.workspace / avatar_rel).is_file())

        # Place an orphan file in media/avatars/
        orphan_file = self.workspace / "media" / "avatars" / "orphan_unused.png"
        orphan_file.write_bytes(TINY_PNG)

        archive_path = Path(self.tmp.name) / "backup.ftree"
        archive_path.write_bytes(b"existing corrupt content")
        export_ftree_package(self.workspace, archive_path)
        self.assertTrue(archive_path.is_file())

        # No leftover temporary files in target directory
        leftovers = [f.name for f in archive_path.parent.iterdir() if f.name.startswith(".tmp_")]
        self.assertEqual(leftovers, [])

        with zipfile.ZipFile(archive_path, "r") as zf:
            names = set(zf.namelist())
            self.assertIn("meta.json", names)
            self.assertIn("family.db", names)
            self.assertIn(avatar_rel, names)
            self.assertNotIn("media/avatars/orphan_unused.png", names)
            exported_meta = json.loads(zf.read("meta.json").decode("utf-8"))
            self.assertEqual(exported_meta["person_count"], 1)
            self.assertEqual(exported_meta["format_version"], 1)
            self.assertEqual(exported_meta["checksum_algorithm"], "sha256")
            self.assertIn("family.db", exported_meta["checksums"])
            self.assertIn(avatar_rel, exported_meta["checksums"])
            self.assertEqual(len(exported_meta["checksums"]["family.db"]), 64)

        # Import into fresh workspace
        ws2 = Path(self.tmp.name) / "ws2"
        meta = import_ftree_package(archive_path, ws2)
        self.assertEqual(meta.person_count, 1)
        self.assertEqual(meta.checksum_algorithm, "sha256")
        self.assertIn("family.db", meta.checksums)
        self.assertEqual(
            meta.checksums["undo.json"],
            hashlib.sha256((ws2 / "undo.json").read_bytes()).hexdigest(),
        )
        self.assertTrue((ws2 / avatar_rel).is_file())

        # Zip Slip attack archive must be rejected
        bad_zip = Path(self.tmp.name) / "evil.ftree"
        with zipfile.ZipFile(bad_zip, "w") as zf:
            zf.writestr("../../evil.txt", "pwned")
        with self.assertRaises(PackageError):
            import_ftree_package(bad_zip, ws2)

    def test_package_export_failure_preserves_existing_file_and_cleans_temp(self) -> None:
        self.service.create_person({"full_name": "Sikertelen Mentés", "birth_date": "1980"})
        archive_path = Path(self.tmp.name) / "existing.ftree"
        existing_content = b"existing archive"
        archive_path.write_bytes(existing_content)

        fsync_calls = 0
        real_fsync = os.fsync

        def fail_archive_fsync(file_descriptor: int) -> None:
            nonlocal fsync_calls
            fsync_calls += 1
            if fsync_calls == 2:
                raise OSError("simulated archive fsync failure")
            real_fsync(file_descriptor)

        with mock.patch("backend.package.os.fsync", side_effect=fail_archive_fsync):
            with self.assertRaises(PackageError) as ctx:
                export_ftree_package(self.workspace, archive_path)

        self.assertEqual(ctx.exception.code, "PACKAGE_EXPORT_ERROR")
        self.assertEqual(archive_path.read_bytes(), existing_content)
        leftovers = [
            path.name for path in archive_path.parent.iterdir() if path.name.startswith(".tmp_export_")
        ]
        self.assertEqual(leftovers, [])

    def test_ftree_import_rejects_parent_child_cycles_without_changing_workspace(self) -> None:
        source = FamilyTreeService(Path(self.tmp.name) / "cyclic_source")
        parent = source.create_person({"full_name": "Csomag szülő"})
        child = source.create_person({"full_name": "Csomag gyermek"})
        source_conn = connect_sqlite(source.db_path)
        try:
            source_conn.executemany(
                """
                INSERT INTO parent_child (child_id, parent_id, relation_type, created_at)
                VALUES (?, ?, ?, ?);
                """,
                [
                    (child["id"], parent["id"], "biological", "2026-01-01T00:00:00Z"),
                    (parent["id"], child["id"], "adoptive", "2026-01-01T00:00:00Z"),
                ],
            )
            source_conn.commit()
        finally:
            source_conn.close()

        archive_path = Path(self.tmp.name) / "cyclic.ftree"
        export_ftree_package(source.workspace_dir, archive_path)
        existing = self.service.create_person({"full_name": "Meglévő célfa"})

        with self.assertRaises(PackageError) as ctx:
            self.service.import_package(archive_path)

        self.assertEqual(ctx.exception.code, "INVALID_PARENT_CHILD_CYCLE")
        self.assertEqual(self._parent_child_pairs(), set())
        self.assertEqual(
            [person["id"] for person in self.service.get_tree_snapshot()["persons"]],
            [existing["id"]],
        )

    def test_checksum_mismatch_detection_and_legacy_fallback(self) -> None:
        p = self.service.create_person({"full_name": "Ellenőrző Béla", "birth_date": "1975"})
        upload_res = self.service.upload_person_avatar(p["id"], TINY_PNG)
        avatar_rel = upload_res["person"]["avatar_path"]

        archive_path = Path(self.tmp.name) / "valid.ftree"
        export_ftree_package(self.workspace, archive_path)

        # 1. Tampering with family.db must raise CHECKSUM_MISMATCH and preserve existing workspace
        tampered_db_zip = Path(self.tmp.name) / "tampered_db.ftree"
        with zipfile.ZipFile(archive_path, "r") as zin, zipfile.ZipFile(tampered_db_zip, "w") as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if item.filename == "family.db":
                    data = data[:-4] + b"XXXX"
                zout.writestr(item.filename, data)

        ws_target = Path(self.tmp.name) / "ws_target"
        target_service = FamilyTreeService(ws_target)
        target_service.create_person({"full_name": "Eredeti Személy"})

        with self.assertRaises(PackageError) as cm_ctx:
            target_service.import_package(tampered_db_zip)
        self.assertEqual(cm_ctx.exception.code, "CHECKSUM_MISMATCH")
        self.assertIn("SHA-256", cm_ctx.exception.message)
        # Existing workspace & undo stack must remain untouched
        snap_after = target_service.get_tree_snapshot()
        self.assertEqual(snap_after["persons"][0]["full_name"], "Eredeti Személy")
        self.assertTrue(snap_after["undo"]["can_undo"])
        # No leftover temporary files
        leftovers = [f.name for f in ws_target.iterdir() if f.name.startswith(".tmp_")]
        self.assertEqual(leftovers, [])

        # 2. Tampering with a media file must raise CHECKSUM_MISMATCH
        tampered_media_zip = Path(self.tmp.name) / "tampered_media.ftree"
        with zipfile.ZipFile(archive_path, "r") as zin, zipfile.ZipFile(tampered_media_zip, "w") as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if item.filename == avatar_rel:
                    data = TINY_PNG_ALT
                zout.writestr(item.filename, data)

        with self.assertRaises(PackageError) as media_ctx:
            target_service.import_package(tampered_media_zip)
        self.assertEqual(media_ctx.exception.code, "CHECKSUM_MISMATCH")

        # 3. Missing checksum-protected media file must raise CHECKSUM_MISMATCH
        missing_media_zip = Path(self.tmp.name) / "missing_media.ftree"
        with zipfile.ZipFile(archive_path, "r") as zin, zipfile.ZipFile(missing_media_zip, "w") as zout:
            for item in zin.infolist():
                if item.filename == avatar_rel:
                    continue
                zout.writestr(item.filename, zin.read(item.filename))

        with self.assertRaises(PackageError) as missing_ctx:
            target_service.import_package(missing_media_zip)
        self.assertEqual(missing_ctx.exception.code, "CHECKSUM_MISMATCH")

        # 4. Legacy archive without checksums loads cleanly with a Hungarian warning
        legacy_zip = Path(self.tmp.name) / "legacy.ftree"
        with zipfile.ZipFile(archive_path, "r") as zin, zipfile.ZipFile(legacy_zip, "w") as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if item.filename == "meta.json":
                    meta_obj = json.loads(data.decode("utf-8"))
                    meta_obj.pop("checksums", None)
                    meta_obj.pop("checksum_algorithm", None)
                    data = json.dumps(meta_obj, ensure_ascii=False).encode("utf-8")
                zout.writestr(item.filename, data)

        legacy_res = target_service.import_package(legacy_zip)
        self.assertIsNotNone(legacy_res["warning"])
        self.assertIn("régebbi", legacy_res["warning"].lower())
        self.assertEqual(legacy_res["tree"]["persons"][0]["full_name"], "Ellenőrző Béla")
        # Re-exporting creates protected checksums
        reexported = Path(self.tmp.name) / "reexported.ftree"
        target_service.export_package(reexported)
        with zipfile.ZipFile(reexported, "r") as zf:
            re_meta = json.loads(zf.read("meta.json").decode("utf-8"))
            self.assertIn("family.db", re_meta["checksums"])

    def test_undo_stack_limit_25_steps(self) -> None:
        self.assertEqual(MAX_UNDO_STEPS, 25)
        for idx in range(30):
            self.service.create_person({"full_name": f"Személy {idx + 1}"})

        snap = self.service.get_tree_snapshot()
        self.assertEqual(snap["meta"]["person_count"], 30)
        self.assertEqual(snap["undo"]["steps_available"], 25)

        undone_count = 0
        for _ in range(25):
            res = self.service.undo_last_action()
            self.assertTrue(res["message"].startswith("Visszavonva:"))
            undone_count += 1
        self.assertEqual(undone_count, 25)

        after_snap = self.service.get_tree_snapshot()
        self.assertEqual(after_snap["meta"]["person_count"], 5)
        self.assertFalse(after_snap["undo"]["can_undo"])
        self.assertEqual(after_snap["undo"]["steps_available"], 0)

        with self.assertRaises(ValidationError) as empty_undo:
            self.service.undo_last_action()
        self.assertIn("Nincs visszavonható", empty_undo.exception.message)

    def test_sources_crud_ftree_persistence_and_v1_migration(self) -> None:
        p1 = self.service.create_person({"full_name": "Kovács János", "birth_date": "1902"})
        p2 = self.service.create_person({"full_name": "Kovács Béla", "birth_date": "1930"})

        # Add a new source directly to person
        added = self.service.add_source_to_person(
            p1["id"],
            {
                "source_type": "registry",
                "title": "Szegedi Római Katolikus Anyakönyv",
                "reference": "1902 / 48. folyószám",
                "notes": "Keresztelési bejegyzés jó állapotban.",
                "citation_note": "48. lap, 2. sor",
            },
        )
        src_id = added["source"]["id"]
        self.assertEqual(len(added["sources"]), 1)
        self.assertEqual(added["sources"][0]["source"]["source_type"], "registry")
        self.assertEqual(added["sources"][0]["citation_note"], "48. lap, 2. sor")

        # Link the same existing source to second person with a different citation_note
        linked_p2 = self.service.add_source_to_person(
            p2["id"],
            {"source_id": src_id, "citation_note": "1930 / 12. bejegyzés"},
        )
        self.assertEqual(len(linked_p2["sources"]), 1)
        self.assertEqual(linked_p2["sources"][0]["source"]["id"], src_id)

        # Snapshot and person bundle expose sources
        snap = self.service.get_tree_snapshot()
        self.assertEqual(len(snap["sources"]), 1)
        bundle = self.service.get_person_bundle(p1["id"])
        self.assertEqual(len(bundle["sources"]), 1)

        # Invalid source type is rejected with clear Hungarian message
        with self.assertRaises(ValidationError) as bad_type:
            self.service.add_source_to_person(
                p1["id"],
                {"source_type": "invalid_type", "title": "Hibás típus"},
            )
        self.assertIn("forrástípus", bad_type.exception.message.lower())

        # Export to .ftree and re-import into fresh workspace preserves sources & links
        archive = Path(self.tmp.name) / "with_sources.ftree"
        self.service.export_package(archive)
        ws_imported = Path(self.tmp.name) / "ws_sources"
        svc_imported = FamilyTreeService(ws_imported)
        svc_imported.import_package(archive)
        imported_bundle = svc_imported.get_person_bundle(p1["id"])
        self.assertEqual(len(imported_bundle["sources"]), 1)
        self.assertEqual(imported_bundle["sources"][0]["source"]["title"], "Szegedi Római Katolikus Anyakönyv")

        # Unlink & undo restores link
        self.service.remove_source_from_person(p1["id"], src_id)
        self.assertEqual(len(self.service.get_person_bundle(p1["id"])["sources"]), 0)
        self.service.undo_last_action()
        self.assertEqual(len(self.service.get_person_bundle(p1["id"])["sources"]), 1)

        # Deleting source removes link cleanly
        self.service.delete_source(src_id)
        self.assertEqual(len(self.service.get_tree_snapshot()["sources"]), 0)
        self.assertEqual(len(self.service.get_person_bundle(p2["id"])["sources"]), 0)

        # Test v1 -> v2 schema migration on an imported legacy SQLite database
        v1_db = Path(self.tmp.name) / "v1.db"
        v1_conn = sqlite3.connect(str(v1_db))
        v1_conn.executescript(
            """
            CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL);
            INSERT INTO schema_migrations VALUES (1, 'initial_schema', '2026-01-01T00:00:00Z');
            CREATE TABLE tree_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL);
            INSERT INTO tree_settings VALUES ('tree_name', 'Régi v1 fa', '2026-01-01T00:00:00Z');
            CREATE TABLE persons (
                id TEXT PRIMARY KEY, full_name TEXT NOT NULL, birth_name TEXT NOT NULL DEFAULT '',
                gender TEXT NOT NULL DEFAULT 'unknown', birth_date TEXT NOT NULL DEFAULT '',
                death_date TEXT NOT NULL DEFAULT '', is_living INTEGER NOT NULL DEFAULT 1,
                avatar_path TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            INSERT INTO persons VALUES ('p_v1', 'Régi Sándor', '', 'male', '1910', '', 0, '', '', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
            CREATE TABLE unions (
                id TEXT PRIMARY KEY, partner1_id TEXT NOT NULL, partner2_id TEXT,
                status TEXT NOT NULL DEFAULT 'married', start_date TEXT NOT NULL DEFAULT '',
                end_date TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE parent_child (
                child_id TEXT NOT NULL, parent_id TEXT NOT NULL, union_id TEXT,
                relation_type TEXT NOT NULL DEFAULT 'biological', created_at TEXT NOT NULL,
                PRIMARY KEY (child_id, parent_id)
            );
            """
        )
        v1_conn.commit()
        v1_conn.close()

        v1_archive = Path(self.tmp.name) / "v1_legacy.ftree"
        v1_meta = {
            "format": "ftree",
            "format_version": 1,
            "schema_version": 1,
            "tree_name": "Régi v1 fa",
            "app_version": "0.1.0",
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
            "person_count": 1,
            "union_count": 0,
            "relation_count": 0,
        }
        with zipfile.ZipFile(v1_archive, "w") as zf:
            zf.writestr("meta.json", json.dumps(v1_meta, ensure_ascii=False))
            zf.write(v1_db, arcname="family.db")

        ws_v1 = Path(self.tmp.name) / "ws_v1_migrated"
        svc_v1 = FamilyTreeService(ws_v1)
        mig_res = svc_v1.import_package(v1_archive)
        self.assertEqual(mig_res["tree"]["persons"][0]["full_name"], "Régi Sándor")
        # Adding a source after importing v1 archive works immediately on migrated schema
        svc_v1.add_source_to_person("p_v1", {"source_type": "photo", "title": "Családi portré"})
        self.assertEqual(len(svc_v1.get_person_bundle("p_v1")["sources"]), 1)

    def test_gedcom_roundtrip_and_invalid_handling(self) -> None:
        self.service.seed_sample_family()
        persons_by_name = {p["full_name"]: p for p in self.service.get_tree_snapshot()["persons"]}
        peter = persons_by_name["Kovács Péter"]
        kata = persons_by_name["Kovács Kata"]

        self.service.add_source_to_person(
            peter["id"],
            {
                "source_type": "oral_history",
                "title": "Nagymama visszaemlékezése",
                "reference": "2020-as családi hangfelvétel",
                "notes": "Szegedi műhely története.",
                "citation_note": "12:30-tól",
            },
        )
        # Mark one child relation as adoptive to check PEDI / _PEDI round-trip
        self.service.add_parent_child(
            {
                "child_id": kata["id"],
                "parent_id": peter["id"],
                "union_id": self.service.get_person_bundle(peter["id"])["unions"][0]["id"],
                "relation_type": "adoptive",
            }
        )

        ged_text = self.service.export_gedcom()
        self.assertIn("0 HEAD", ged_text)
        self.assertIn("2 VERS 7.0.0", ged_text)
        self.assertNotIn("1 CHAR", ged_text)
        self.assertIn("Kovács–Nagy családfa", ged_text)
        self.assertIn("Nagymama visszaemlékezése", ged_text)
        self.assertIn("2 PEDI ADOPTED", ged_text)

        # Invalid/empty GEDCOM must raise PackageError and keep target workspace untouched
        ws_other = Path(self.tmp.name) / "ws_ged"
        other_svc = FamilyTreeService(ws_other)
        other_svc.create_person({"full_name": "Meglévő Tag"})

        with self.assertRaises(PackageError) as empty_ctx:
            other_svc.import_gedcom(b"   ")
        self.assertEqual(empty_ctx.exception.code, "EMPTY_GEDCOM")

        with self.assertRaises(PackageError) as no_indi_ctx:
            other_svc.import_gedcom(f"{GEDCOM_HEADER}0 TRLR\n".encode("utf-8"))
        self.assertEqual(no_indi_ctx.exception.code, "EMPTY_GEDCOM_RECORDS")

        # Same person HUSB + CHIL skips self-parent; test genuine 2-node cycle A->B->A
        two_node_cycle = (
            GEDCOM_HEADER +
            "0 @I1@ INDI\n1 NAME /Teszt/ Egy\n"
            "0 @I2@ INDI\n1 NAME /Teszt/ Kettő\n"
            "0 @F1@ FAM\n1 HUSB @I1@\n1 CHIL @I2@\n"
            "0 @F2@ FAM\n1 HUSB @I2@\n1 CHIL @I1@\n"
            "0 TRLR\n"
        ).encode("utf-8")
        with self.assertRaises(PackageError) as cycle_ctx:
            other_svc.import_gedcom(two_node_cycle)
        self.assertEqual(cycle_ctx.exception.code, "INVALID_GEDCOM_CYCLE")

        # Existing workspace remained untouched across all failures
        self.assertEqual(other_svc.get_tree_snapshot()["persons"][0]["full_name"], "Meglévő Tag")
        self.assertEqual(self._parent_child_pairs(other_svc), set())

        # Valid GEDCOM import succeeds and supports undo back to previous tree
        imp_res = other_svc.import_gedcom(ged_text.encode("utf-8"))
        self.assertEqual(imp_res["imported"]["person_count"], 7)
        self.assertEqual(imp_res["imported"]["union_count"], 3)
        self.assertEqual(imp_res["imported"]["source_count"], 1)
        self.assertEqual(imp_res["meta"]["tree_name"], "Kovács–Nagy családfa")

        imp_by_name = {p["full_name"]: p for p in imp_res["tree"]["persons"]}
        imp_peter = other_svc.get_person_bundle(imp_by_name["Kovács Péter"]["id"])
        self.assertEqual(len(imp_peter["sources"]), 1)
        self.assertEqual(imp_peter["sources"][0]["source"]["source_type"], "oral_history")
        self.assertEqual(imp_peter["sources"][0]["citation_note"], "12:30-tól")

        imp_kata = other_svc.get_person_bundle(imp_by_name["Kovács Kata"]["id"])
        adoptive_links = [l for l in imp_kata["parents"] if l["relation_type"] == "adoptive"]
        self.assertGreaterEqual(len(adoptive_links), 1)

        # Undo restores "Meglévő Tag"
        undone = other_svc.undo_last_action()
        self.assertEqual(undone["tree"]["meta"]["person_count"], 1)
        self.assertEqual(undone["tree"]["persons"][0]["full_name"], "Meglévő Tag")

    def test_gedcom_names_relationship_aliases_and_inline_sources_roundtrip(self) -> None:
        tree_name = "Árvíz @Family@ & család"
        named = FamilyTreeService(Path(self.tmp.name) / "named")
        named.create_new_tree(tree_name)
        named.create_person({"full_name": "Névteszt személy"})
        first_export = named.export_gedcom()
        self.assertEqual(
            parse_gedcom_bytes(first_export.encode("utf-8")).tree_name,
            tree_name,
        )
        imported = FamilyTreeService(Path(self.tmp.name) / "named-again")
        imported.import_gedcom(first_export.encode("utf-8"))
        self.assertEqual(
            parse_gedcom_bytes(imported.export_gedcom().encode("utf-8")).tree_name,
            tree_name,
        )

        gedcom = (
            GEDCOM_HEADER
            + "1 _TREE Családfa\n"
            + "0 @S1@ SOUR\n1 TITL Anyakönyvi kivonat\n"
            + "0 @I1@ INDI\n1 NAME /Szülő/ Éva\n"
            + "0 @I2@ INDI\n1 NAME /Örökbefogadott/ Béla\n1 NOTE roundtrip-child:adopted\n1 FAMC @F1@\n"
            + "1 SOUR Contact @\n2 PAGE Szóbeli közlés\n1 SOUR @S1@\n2 PAGE 12. oldal\n"
            + "0 @I3@ INDI\n1 NAME /Vér szerinti/ Katalin\n1 NOTE roundtrip-child:birth\n1 FAMC @F1@\n"
            + "0 @I4@ INDI\n1 NAME /Nevelt/ László\n1 NOTE roundtrip-child:foster\n1 FAMC @F1@\n"
            + "0 @F1@ FAM\n1 HUSB @I1@\n"
            + "1 CHIL @I2@\n2 _PEDI adopted\n"
            + "1 CHIL @I3@\n2 _PEDI birth\n"
            + "1 CHIL @I4@\n2 _PEDI foster\n"
            + "0 TRLR\n"
        ).encode("utf-8")
        family = FamilyTreeService(Path(self.tmp.name) / "aliases")
        family.import_gedcom(gedcom)
        relations = {
            person["full_name"]: {parent["relation_type"] for parent in family.get_person_bundle(person["id"])["parents"]}
            for person in family.get_tree_snapshot()["persons"]
            if person["full_name"] != "Szülő Éva"
        }
        self.assertEqual(relations["Örökbefogadott Béla"], {"adoptive"})
        self.assertEqual(relations["Vér szerinti Katalin"], {"biological"})
        self.assertEqual(relations["Nevelt László"], {"foster"})
        child_relations = {
            person["notes"]: tuple(
                sorted(link["relation_type"] for link in family.get_person_bundle(person["id"])["parents"])
            )
            for person in family.get_tree_snapshot()["persons"]
            if person["notes"].startswith("roundtrip-child:")
        }
        bundle = next(
            family.get_person_bundle(person["id"])
            for person in family.get_tree_snapshot()["persons"]
            if person["full_name"] == "Örökbefogadott Béla"
        )
        source_titles = {link["source"]["title"] for link in bundle["sources"]}
        self.assertEqual(source_titles, {"Anyakönyvi kivonat", "Contact @"})

        roundtrip = FamilyTreeService(Path(self.tmp.name) / "aliases-again")
        roundtrip.import_gedcom(family.export_gedcom().encode("utf-8"))
        roundtrip_relations = {
            person["notes"]: tuple(
                sorted(
                    link["relation_type"]
                    for link in roundtrip.get_person_bundle(person["id"])["parents"]
                )
            )
            for person in roundtrip.get_tree_snapshot()["persons"]
            if person["notes"].startswith("roundtrip-child:")
        }
        expected_relations = {
            "roundtrip-child:adopted": ("adoptive",),
            "roundtrip-child:birth": ("biological",),
            "roundtrip-child:foster": ("foster",),
        }
        self.assertEqual(child_relations, expected_relations)
        self.assertEqual(roundtrip_relations, expected_relations)
        swapped_relations = dict(roundtrip_relations)
        swapped_relations["roundtrip-child:adopted"], swapped_relations["roundtrip-child:birth"] = (
            swapped_relations["roundtrip-child:birth"],
            swapped_relations["roundtrip-child:adopted"],
        )
        self.assertNotEqual(swapped_relations, expected_relations)

    def test_gedcom_literal_note_text_and_multiline_citations_roundtrip(self) -> None:
        tree = FamilyTreeService(Path(self.tmp.name) / "literal-note")
        tree.create_new_tree("Árvíz @Family@")
        person = tree.create_person(
            {"full_name": "Személy @Archive@", "notes": "@Archive@"}
        )
        multiline_person = tree.create_person(
            {
                "full_name": "Többsoros jegyzet",
                "notes": "Első sor\n@Archive@\nHarmadik sor",
            }
        )
        partner = tree.create_person({"full_name": "Másik személy"})
        tree.create_union(
            {
                "partner1_id": person["id"],
                "partner2_id": partner["id"],
                "notes": "@Archive@",
            }
        )
        source = tree.add_source_to_person(
            person["id"],
            {
                "source_type": "document",
                "title": "Levéltári forrás",
                "notes": "@Archive@",
                "citation_note": "12. oldal\nmásodik sor",
            },
        )["source"]

        exported = tree.export_gedcom()
        self.assertIn("2 CONT @@Archive@@", exported)
        self.assertIn("3 CONT második sor", exported)
        imported = FamilyTreeService(Path(self.tmp.name) / "literal-note-again")
        imported.import_gedcom(exported.encode("utf-8"))
        snapshot = imported.get_tree_snapshot()
        people = {item["full_name"]: item for item in snapshot["persons"]}
        self.assertEqual(people["Személy @Archive@"]["notes"], "@Archive@")
        self.assertEqual(
            people["Többsoros jegyzet"]["notes"],
            "Első sor\n@Archive@\nHarmadik sor",
        )
        imported_union = next(item for item in snapshot["unions"] if item["notes"] == "@Archive@")
        self.assertEqual(imported_union["notes"], "@Archive@")
        imported_source = next(item for item in snapshot["sources"] if item["title"] == source["title"])
        self.assertEqual(imported_source["notes"], "@Archive@")
        citation = imported.get_person_bundle(people["Személy @Archive@"]["id"])["sources"][0]
        self.assertEqual(citation["citation_note"], "12. oldal\nmásodik sor")

        second_import = parse_gedcom_bytes(imported.export_gedcom().encode("utf-8"))
        parsed_people = {item["full_name"]: item for item in second_import.persons}
        self.assertEqual(parsed_people["Személy @Archive@"]["notes"], "@Archive@")
        self.assertEqual(
            parsed_people["Többsoros jegyzet"]["notes"],
            "Első sor\n@Archive@\nHarmadik sor",
        )
        self.assertEqual(second_import.unions[0]["notes"], "@Archive@")
        self.assertEqual(second_import.sources[0]["notes"], "@Archive@")
        self.assertEqual(second_import.person_sources[0]["citation_note"], "12. oldal\nmásodik sor")

    def test_event_source_citations_are_validated_and_not_silently_discarded(self) -> None:
        before = self.service.get_tree_snapshot()
        valid_event_citation = (
            GEDCOM_HEADER
            + "0 @S1@ SOUR\n1 TITL Existing source\n"
            + "0 @I1@ INDI\n1 NAME /Személy/ Teszt\n"
            + "1 BIRT\n2 DATE 12 JAN 1980\n2 SOUR @S1@\n0 TRLR\n"
        ).encode("utf-8")
        with self.assertRaises(PackageError) as unsupported:
            self.service.import_gedcom(valid_event_citation)
        self.assertEqual(unsupported.exception.code, "UNSUPPORTED_GEDCOM_RECORD")
        self.assertEqual(self.service.get_tree_snapshot(), before)

        missing_event_citation = valid_event_citation.replace(
            b"2 SOUR @S1@", b"2 SOUR @S404@"
        )
        with self.assertRaises(PackageError) as unresolved:
            self.service.import_gedcom(missing_event_citation)
        self.assertEqual(unresolved.exception.code, "UNRESOLVED_GEDCOM_REFERENCE")
        self.assertEqual(self.service.get_tree_snapshot(), before)

        multiple_citations = (
            GEDCOM_HEADER
            + "0 @S1@ SOUR\n1 TITL First source\n"
            + "0 @S2@ SOUR\n1 TITL Second source\n"
            + "0 @I1@ INDI\n1 NAME /Személy/ Teszt\n"
            + "1 BIRT\n2 SOUR @S1@\n2 SOUR @S2@\n"
            + "1 DEAT Y\n2 SOUR @S2@\n2 SOUR @S404@\n0 TRLR\n"
        ).encode("utf-8")
        with self.assertRaises(PackageError) as multiple_unresolved:
            parse_gedcom_bytes(multiple_citations)
        self.assertEqual(
            multiple_unresolved.exception.code,
            "UNRESOLVED_GEDCOM_REFERENCE",
        )

    def _gedcom_with_famc_pedi(self, pedi_values: list[str]) -> bytes:
        lines = [
            GEDCOM_HEADER,
            "0 @I1@ INDI\n1 NAME /Szülő/ Éva\n",
        ]
        child_xrefs = []
        for index, value in enumerate(pedi_values, start=2):
            xref = f"@I{index}@"
            child_xrefs.append(xref)
            pedi_line = f"2 PEDI {value}\n" if value else "2 PEDI\n"
            lines.append(
                f"0 {xref} INDI\n"
                f"1 NAME /Gyermek{index}/ Teszt\n"
                "1 FAMC @F1@\n"
                f"{pedi_line}"
            )
        lines.extend(
            [
                "0 @F1@ FAM\n1 HUSB @I1@\n",
                *(f"1 CHIL {xref}\n" for xref in child_xrefs),
                "0 TRLR\n",
            ]
        )
        return "".join(lines).encode("utf-8")

    def test_famc_pedi_aliases_internal_types_and_roundtrip(self) -> None:
        cases = [
            ("birth", "biological"),
            ("adopted", "adoptive"),
            ("biological", "biological"),
            ("adoptive", "adoptive"),
            ("step", "step"),
            ("foster", "foster"),
            ("guardian", "guardian"),
        ]
        raw_gedcom = self._gedcom_with_famc_pedi([value for value, _ in cases])
        parsed = parse_gedcom_bytes(raw_gedcom)
        expected = [relation_type for _, relation_type in cases]
        self.assertEqual(
            [relation["relation_type"] for relation in parsed.relations],
            expected,
        )

        imported = FamilyTreeService(Path(self.tmp.name) / "famc-pedi")
        imported.import_gedcom(raw_gedcom)
        roundtrip = parse_gedcom_bytes(imported.export_gedcom().encode("utf-8"))
        self.assertEqual(
            [relation["relation_type"] for relation in roundtrip.relations],
            expected,
        )

    def test_invalid_famc_pedi_is_rejected_without_changing_workspace(self) -> None:
        before = self.service.get_tree_snapshot()
        for value in ("unknown", ""):
            with self.subTest(value=value):
                with self.assertRaises(PackageError) as ctx:
                    self.service.import_gedcom(self._gedcom_with_famc_pedi([value]))
                self.assertEqual(ctx.exception.code, "INVALID_GEDCOM_FAMILY")
                self.assertEqual(self.service.get_tree_snapshot(), before)

    def test_gedcom_nested_validation_is_iterative_and_rejects_bad_levels(self) -> None:
        deeply_nested = (
            GEDCOM_HEADER
            + "0 @I1@ INDI\n1 NAME /Mély/ Teszt\n1 _EXT\n"
            + "".join(f"{level} _NEST\n" for level in range(2, 1102))
            + "0 TRLR\n"
        )
        parsed = parse_gedcom_bytes(deeply_nested.encode("utf-8"))
        self.assertEqual(len(parsed.persons), 1)

        deep_service = FamilyTreeService(Path(self.tmp.name) / "deep-json")
        before = deep_service.get_tree_snapshot()
        with self.assertRaises(PackageError) as depth_error:
            deep_service.import_gedcom(deeply_nested.encode("utf-8"))
        self.assertEqual(depth_error.exception.code, "GEDCOM_NESTING_LIMIT")
        self.assertEqual(deep_service.get_tree_snapshot(), before)

        malformed = GEDCOM_HEADER + "0 @I1@ INDI\n1 _EXT\n3 _SKIP\n0 TRLR\n"
        with self.assertRaises(PackageError) as ctx:
            parse_gedcom_bytes(malformed.encode("utf-8"))
        self.assertEqual(ctx.exception.code, "INVALID_GEDCOM")


    def test_unknown_parent_slot_crud_resolve_undo_and_ftree_roundtrip(self) -> None:
        child = self.service.create_person({"full_name": "Ismeretlen szülő gyermeke"})
        slot = self.service.add_unknown_parent_slot({"expected_workspace_revision": self.service.get_tree_snapshot()["workspace_revision"], "child_id": child["id"]})
        snapshot = self.service.get_tree_snapshot()
        self.assertEqual(len(snapshot["unknown_parent_slots"]), 1)
        self.assertEqual(snapshot["unknown_parent_slots"][0]["id"], slot["id"])

        archive = Path(self.tmp.name) / "unknown-parent.ftree"
        self.service.export_package(archive)
        restored = FamilyTreeService(Path(self.tmp.name) / "unknown-parent-restored")
        restored.import_package(archive)
        self.assertEqual(
            restored.get_tree_snapshot()["unknown_parent_slots"][0]["child_id"],
            child["id"],
        )

        parent = self.service.create_person({"full_name": "Később azonosított szülő"})
        resolved = self.service.resolve_unknown_parent_slot(
            slot["id"], {"expected_workspace_revision": self.service.get_tree_snapshot()["workspace_revision"], "parent_id": parent["id"]}
        )
        self.assertEqual(resolved["relation"]["parent_id"], parent["id"])
        self.assertEqual(self.service.get_tree_snapshot()["unknown_parent_slots"], [])
        self.service.undo_last_action()
        self.assertEqual(len(self.service.get_tree_snapshot()["unknown_parent_slots"]), 1)
        self.assertEqual(len(self.service.get_tree_snapshot()["parent_child"]), 0)

    def test_failed_unknown_slot_mutations_do_not_change_undo_history(self) -> None:
        child = self.service.create_person({"full_name": "Undo teszt gyermek"})
        parent = self.service.create_person({"full_name": "Undo teszt szülő"})
        initial_revision = self.service.get_tree_snapshot()["workspace_revision"]
        slot = self.service.add_unknown_parent_slot({"expected_workspace_revision": initial_revision, "child_id": child["id"]})
        revision = self.service.get_tree_snapshot()["workspace_revision"]

        operations = [
            (
                "create_unknown_parent_slot",
                lambda: self.service.add_unknown_parent_slot({"expected_workspace_revision": revision, "child_id": child["id"], "relation_type": "foster"}),
            ),
            (
                "delete_unknown_parent_slot",
                lambda: self.service.delete_unknown_parent_slot(slot["id"], revision),
            ),
            (
                "upsert_parent_child",
                lambda: self.service.resolve_unknown_parent_slot(slot["id"], {"expected_workspace_revision": revision, "parent_id": parent["id"]}),
            ),
        ]
        for method_name, operation in operations:
            with self.subTest(operation=method_name):
                original_history = [mock.Mock(label="oldest") for _ in range(MAX_UNDO_STEPS)]
                self.service._undo_stack = list(original_history)
                with mock.patch.object(
                    FamilyRepository,
                    method_name,
                    side_effect=sqlite3.OperationalError("database or disk is full"),
                ):
                    with self.assertRaises(sqlite3.OperationalError):
                        operation()
                self.assertEqual(self.service._undo_stack, original_history)

    def test_unknown_parent_slot_gedcom_roundtrip(self) -> None:
        child = self.service.create_person({"full_name": "GEDCOM ismeretlen szülő gyermeke"})
        self.service.add_unknown_parent_slot({"expected_workspace_revision": self.service.get_tree_snapshot()["workspace_revision"], "child_id": child["id"]})
        exported = self.service.export_gedcom()
        self.assertIn("1 _UNKPS Y", exported)
        self.assertEqual(exported.count("1 FAMC "), 0)

        restored = FamilyTreeService(Path(self.tmp.name) / "unknown-parent-gedcom")
        restored.import_gedcom(exported.encode("utf-8"))
        snapshot = restored.get_tree_snapshot()
        self.assertEqual(len(snapshot["unknown_parent_slots"]), 1)
        restored_child = next(
            person for person in snapshot["persons"]
            if person["full_name"] == "GEDCOM ismeretlen szülő gyermeke"
        )
        self.assertEqual(
            snapshot["unknown_parent_slots"][0]["child_id"], restored_child["id"]
        )
        self.assertEqual(snapshot["parent_child"], [])


    def test_gedcom_roundtrip_keeps_linked_and_unlinked_same_type_slots_distinct(self) -> None:
        child = self.service.create_person({"full_name": "Kétféle adoptív hely gyermeke"})
        parent_a = self.service.create_person({"full_name": "Slot unió szülő A"})
        parent_b = self.service.create_person({"full_name": "Slot unió szülő B"})
        union = self.service.create_union({
            "partner1_id": parent_a["id"],
            "partner2_id": parent_b["id"],
            "status": "partner",
        })
        self.service.add_unknown_parent_slot({"expected_workspace_revision": self.service.get_tree_snapshot()["workspace_revision"],
            "child_id": child["id"], "union_id": union["id"], "relation_type": "adoptive"
        })
        self.service.add_unknown_parent_slot({"expected_workspace_revision": self.service.get_tree_snapshot()["workspace_revision"],
            "child_id": child["id"], "relation_type": "adoptive"
        })

        exported = self.service.export_gedcom()
        restored = FamilyTreeService(Path(self.tmp.name) / "linked-and-unlinked-slots")
        restored.import_gedcom(exported.encode("utf-8"))
        restored_child = next(
            person for person in restored.get_tree_snapshot()["persons"]
            if person["full_name"] == "Kétféle adoptív hely gyermeke"
        )
        slots = [
            slot for slot in restored.get_tree_snapshot()["unknown_parent_slots"]
            if slot["child_id"] == restored_child["id"]
        ]
        self.assertEqual(len(slots), 2)
        self.assertEqual({slot["relation_type"] for slot in slots}, {"adoptive"})
        self.assertEqual(sum(slot["union_id"] is None for slot in slots), 1)
        self.assertEqual(sum(slot["union_id"] is not None for slot in slots), 1)

    def test_unknown_parent_union_roundtrip_preserves_each_union(self) -> None:
        child = self.service.create_person({"full_name": "Több unionos gyermek"})
        parent_a = self.service.create_person({"full_name": "Első szülő"})
        parent_b = self.service.create_person({"full_name": "Második szülő"})
        parent_c = self.service.create_person({"full_name": "Harmadik szülő"})
        union_a = self.service.create_union({"partner1_id": parent_a["id"], "partner2_id": parent_b["id"], "status": "partner"})
        union_b = self.service.create_union({"partner1_id": parent_a["id"], "partner2_id": parent_c["id"], "status": "partner"})
        self.service.add_unknown_parent_slot({"expected_workspace_revision": self.service.get_tree_snapshot()["workspace_revision"], "child_id": child["id"], "union_id": union_a["id"], "relation_type": "adoptive"})
        self.service.add_unknown_parent_slot({"expected_workspace_revision": self.service.get_tree_snapshot()["workspace_revision"], "child_id": child["id"], "union_id": union_a["id"], "relation_type": "foster"})
        self.service.add_unknown_parent_slot({"expected_workspace_revision": self.service.get_tree_snapshot()["workspace_revision"], "child_id": child["id"], "union_id": union_b["id"], "relation_type": "adoptive"})
        exported = self.service.export_gedcom()
        self.assertEqual(exported.count("1 _UNKPS Y"), 2)
        self.assertEqual(exported.count("3 _UNKR "), 3)
        restored = FamilyTreeService(Path(self.tmp.name) / "unknown-parent-union-gedcom")
        restored.import_gedcom(exported.encode("utf-8"))
        snapshot = restored.get_tree_snapshot()
        slots = snapshot["unknown_parent_slots"]
        self.assertEqual(len(slots), 3)
        self.assertEqual(len({slot["union_id"] for slot in slots}), 2)
        self.assertTrue(all(slot["union_id"] for slot in slots))
        self.assertEqual({slot["relation_type"] for slot in slots}, {"adoptive", "foster"})
        self.assertEqual({union["id"] for union in snapshot["unions"]}, {slot["union_id"] for slot in slots})
        self.assertEqual(snapshot["parent_child"], [])

    def test_union_scoped_slot_and_known_parent_share_one_gedcom_child(self) -> None:
        child = self.service.create_person({"full_name": "Közös GEDCOM gyermek"})
        parent_a = self.service.create_person({"full_name": "Ismert union partner"})
        parent_b = self.service.create_person({"full_name": "Ismeretlen union partner"})
        union = self.service.create_union({
            "partner1_id": parent_a["id"],
            "partner2_id": parent_b["id"],
            "status": "partner",
        })
        self.service.add_parent_child({
            "child_id": child["id"],
            "parent_id": parent_a["id"],
            "relation_type": "biological",
        })
        self.service.add_unknown_parent_slot({"expected_workspace_revision": self.service.get_tree_snapshot()["workspace_revision"],
            "child_id": child["id"],
            "union_id": union["id"],
            "relation_type": "adoptive",
        })

        exported = self.service.export_gedcom()
        child_lines = [
            line for line in exported.splitlines()
            if line.startswith("1 CHIL ")
        ]
        self.assertEqual(len(child_lines), 1)
        self.assertEqual(exported.count("1 FAMC "), 1)
        self.assertIn("2 _PEDI biological", exported)
        self.assertIn("1 _UNKPS Y", exported)
        self.assertIn("3 _UNKR adoptive", exported)

        restored = FamilyTreeService(Path(self.tmp.name) / "mixed-known-unknown-gedcom")
        restored.import_gedcom(exported.encode("utf-8"))
        snapshot = restored.get_tree_snapshot()
        restored_child = next(
            person for person in snapshot["persons"]
            if person["full_name"] == "Közös GEDCOM gyermek"
        )
        self.assertEqual(len(snapshot["unknown_parent_slots"]), 1)
        self.assertEqual(snapshot["unknown_parent_slots"][0]["union_id"], snapshot["unions"][0]["id"])
        self.assertEqual(len(snapshot["parent_child"]), 1)
        self.assertEqual(snapshot["parent_child"][0]["child_id"], restored_child["id"])
        restored_known_parent = next(
            person for person in snapshot["persons"]
            if person["full_name"] == "Ismert union partner"
        )
        self.assertEqual(snapshot["parent_child"][0]["parent_id"], restored_known_parent["id"])
        self.assertEqual(snapshot["parent_child"][0]["relation_type"], "biological")

    def test_mixed_known_parent_types_are_not_collapsed_by_union_slot(self) -> None:
        child = self.service.create_person({"full_name": "Eltérő típusú szülőkapcsolatok gyermeke"})
        parent_a = self.service.create_person({"full_name": "Adoptív ismert szülő"})
        parent_b = self.service.create_person({"full_name": "Biológiai ismert szülő"})
        union = self.service.create_union({
            "partner1_id": parent_a["id"],
            "partner2_id": parent_b["id"],
            "status": "partner",
        })
        self.service.add_parent_child({
            "child_id": child["id"], "parent_id": parent_a["id"], "relation_type": "adoptive"
        })
        self.service.add_parent_child({
            "child_id": child["id"], "parent_id": parent_b["id"], "relation_type": "biological"
        })
        self.service.add_unknown_parent_slot({"expected_workspace_revision": self.service.get_tree_snapshot()["workspace_revision"],
            "child_id": child["id"], "union_id": union["id"], "relation_type": "foster"
        })

        exported = self.service.export_gedcom()
        self.assertEqual(exported.count("1 _UNKPS Y"), 1)
        restored = FamilyTreeService(Path(self.tmp.name) / "mixed-known-parent-types")
        restored.import_gedcom(exported.encode("utf-8"))
        snapshot = restored.get_tree_snapshot()
        restored_child = next(
            person for person in snapshot["persons"]
            if person["full_name"] == "Eltérő típusú szülőkapcsolatok gyermeke"
        )
        restored_parents = {
            person["full_name"]: relation["relation_type"]
            for relation in snapshot["parent_child"]
            if relation["child_id"] == restored_child["id"]
            for person in snapshot["persons"]
            if person["id"] == relation["parent_id"]
        }
        self.assertEqual(restored_parents, {
            "Adoptív ismert szülő": "adoptive",
            "Biológiai ismert szülő": "biological",
        })
        self.assertTrue(all(
            relation["union_id"] is None
            for relation in snapshot["parent_child"]
            if relation["child_id"] == restored_child["id"]
        ))
        self.assertEqual(len(snapshot["unknown_parent_slots"]), 1)
        self.assertEqual(snapshot["unknown_parent_slots"][0]["relation_type"], "foster")

    def test_mixed_parent_types_keep_explicit_union_assignment_in_gedcom(self) -> None:
        child = self.service.create_person({"full_name": "Unióhoz rendelt eltérő típusú gyermek"})
        parent_a = self.service.create_person({"full_name": "Unió adoptív szülő"})
        parent_b = self.service.create_person({"full_name": "Unió biológiai szülő"})
        union = self.service.create_union({
            "partner1_id": parent_a["id"],
            "partner2_id": parent_b["id"],
            "status": "partner",
        })
        self.service.add_parent_child({
            "child_id": child["id"], "parent_id": parent_a["id"],
            "union_id": union["id"], "relation_type": "adoptive",
        })
        self.service.add_parent_child({
            "child_id": child["id"], "parent_id": parent_b["id"],
            "union_id": union["id"], "relation_type": "biological",
        })
        self.service.add_unknown_parent_slot({"expected_workspace_revision": self.service.get_tree_snapshot()["workspace_revision"],
            "child_id": child["id"], "union_id": union["id"], "relation_type": "foster"
        })

        exported = self.service.export_gedcom()
        self.assertEqual(exported.count("_FTREE_UNION "), 2)
        restored = FamilyTreeService(Path(self.tmp.name) / "mixed-parent-types-with-union")
        restored.import_gedcom(exported.encode("utf-8"))
        snapshot = restored.get_tree_snapshot()
        restored_child = next(
            person for person in snapshot["persons"]
            if person["full_name"] == "Unióhoz rendelt eltérő típusú gyermek"
        )
        restored_relations = [
            relation for relation in snapshot["parent_child"]
            if relation["child_id"] == restored_child["id"]
        ]
        self.assertEqual(
            {relation["relation_type"] for relation in restored_relations},
            {"adoptive", "biological"},
        )
        restored_slot = snapshot["unknown_parent_slots"][0]
        self.assertTrue(all(
            relation["union_id"] == restored_slot["union_id"]
            for relation in restored_relations
        ))

    def test_partnered_legacy_family_level_unkp_y_remains_opaque(self) -> None:
        raw = (
            GEDCOM_HEADER
            + "0 @I1@ INDI\n1 NAME Parent /Example/\n"
            + "0 @I2@ INDI\n1 NAME Child /Example/\n"
            + "0 @F1@ FAM\n1 HUSB @I1@\n1 CHIL @I2@\n1 _UNKP Y\n0 TRLR\n"
        ).encode("utf-8")
        imported = FamilyTreeService(Path(self.tmp.name) / "legacy-family-unkp-y")
        imported.import_gedcom(raw)
        snapshot = imported.get_tree_snapshot()
        self.assertEqual(snapshot["unknown_parent_slots"], [])
        self.assertEqual(len(snapshot["parent_child"]), 1)
        union_id = snapshot["unions"][0]["id"]
        child = next(person for person in snapshot["persons"] if person["full_name"] == "Child Example")
        imported.add_unknown_parent_slot({"expected_workspace_revision": imported.get_tree_snapshot()["workspace_revision"], "child_id": child["id"], "union_id": union_id, "relation_type": "adoptive"})
        exported = imported.export_gedcom()
        self.assertEqual(exported.count("1 _UNKP Y"), 1)
        self.assertEqual(exported.count("1 _UNKPS Y"), 1)
        restored = FamilyTreeService(Path(self.tmp.name) / "legacy-family-unkp-y-roundtrip")
        restored.import_gedcom(exported.encode("utf-8"))
        self.assertEqual(len(restored.get_tree_snapshot()["unknown_parent_slots"]), 1)
        self.assertIn("1 _UNKP Y", restored.export_gedcom())

    def test_legacy_ftree_link_only_y_remains_opaque_and_keeps_union(self) -> None:
        raw = (
            GEDCOM_HEADER
            + "0 @I1@ INDI\n1 NAME Parent /Legacy/\n"
            + "0 @I2@ INDI\n1 NAME Child /Legacy/\n"
            + "0 @F1@ FAM\n1 HUSB @I1@\n1 CHIL @I2@\n"
            + "1 _FTREE_LINK_ONLY Y\n0 TRLR\n"
        ).encode("utf-8")
        restored = FamilyTreeService(Path(self.tmp.name) / "legacy-link-only-y")
        restored.import_gedcom(raw)
        snapshot = restored.get_tree_snapshot()
        self.assertEqual(len(snapshot["unions"]), 1)
        self.assertEqual(len(snapshot["parent_child"]), 1)
        self.assertEqual(snapshot["parent_child"][0]["union_id"], snapshot["unions"][0]["id"])
        exported = restored.export_gedcom()
        self.assertIn("1 _FTREE_LINK_ONLY Y", exported)
        roundtrip = FamilyTreeService(Path(self.tmp.name) / "legacy-link-only-y-roundtrip")
        roundtrip.import_gedcom(exported.encode("utf-8"))
        self.assertEqual(len(roundtrip.get_tree_snapshot()["unions"]), 1)

    def test_new_relation_only_marker_v2_does_not_create_union(self) -> None:
        raw = (
            GEDCOM_HEADER
            + "0 @I1@ INDI\n1 NAME Parent /Link/\n"
            + "0 @I2@ INDI\n1 NAME Child /Link/\n"
            + "0 @F1@ FAM\n1 HUSB @I1@\n1 _FTREE_LINK_ONLY 2\n"
            + "1 CHIL @I2@\n2 _PEDI biological\n0 TRLR\n"
        ).encode("utf-8")
        restored = FamilyTreeService(Path(self.tmp.name) / "relation-only-v2")
        restored.import_gedcom(raw)
        snapshot = restored.get_tree_snapshot()
        self.assertEqual(snapshot["unions"], [])
        self.assertEqual(len(snapshot["parent_child"]), 1)
        self.assertIsNone(snapshot["parent_child"][0]["union_id"])

    def test_unknown_parent_slot_rejects_stale_workspace_revision_after_replacement(self) -> None:
        old_person = self.service.create_person({"full_name": "Régi személy az eredeti fában"})
        old_snapshot = self.service.get_tree_snapshot()
        old_person_id = old_person["id"]
        source = FamilyTreeService(Path(self.tmp.name) / "replacement-source")
        conn, repo = source._repo()
        try:
            repo.create_person(person_id=old_person_id, full_name="Másik személy az új családfában")
        finally:
            conn.close()
        archive = Path(self.tmp.name) / "replacement.ftree"
        source.export_package(archive)
        self.service.import_package(archive)
        replaced = self.service.get_tree_snapshot()
        self.assertNotEqual(old_snapshot["workspace_revision"], replaced["workspace_revision"])
        self.assertEqual(replaced["persons"][0]["full_name"], "Másik személy az új családfában")
        with self.assertRaises(ConflictError) as ctx:
            self.service.add_unknown_parent_slot({
                "child_id": old_person_id,
                "expected_workspace_revision": old_snapshot["workspace_revision"],
                "relation_type": "biological",
            })
        self.assertEqual(ctx.exception.code, "WORKSPACE_REVISION_MISMATCH")
        self.assertEqual(self.service.get_tree_snapshot()["unknown_parent_slots"], [])

    def test_relation_only_gedcom_family_rejects_unpreserved_metadata(self) -> None:
        raw = (
            GEDCOM_HEADER
            + "0 @I1@ INDI\n1 NAME Parent /Example/\n"
            + "0 @I2@ INDI\n1 NAME Child /Example/\n"
            + "0 @F1@ FAM\n1 HUSB @I1@\n1 _FTREE_LINK_ONLY 2\n"
            + "1 CHIL @I2@\n2 _PEDI biological\n"
            + "1 NOTE Do not silently drop this note\n0 TRLR\n"
        ).encode("utf-8")
        with self.assertRaises(PackageError) as ctx:
            parse_gedcom_bytes(raw)
        self.assertEqual(ctx.exception.code, "UNSUPPORTED_GEDCOM_FAMILY_METADATA")

    def test_parentless_unknown_gedcom_family_rejects_nested_metadata(self) -> None:
        raw = (
            GEDCOM_HEADER
            + "0 @I1@ INDI\n1 NAME Child /Example/\n"
            + "0 @F1@ FAM\n1 CHIL @I1@\n2 _UNKP Y\n2 _UNKR biological\n"
            + "2 _CUSTOM Do not drop\n0 TRLR\n"
        ).encode("utf-8")
        with self.assertRaises(PackageError) as ctx:
            parse_gedcom_bytes(raw)
        self.assertEqual(ctx.exception.code, "UNSUPPORTED_UNKNOWN_PARENT_METADATA")

    def test_union_delete_keeps_multiple_slots_and_database_integrity(self) -> None:
        child = self.service.create_person({"full_name": "Törléspróba gyermek"})
        parent_a = self.service.create_person({"full_name": "Törléspróba szülő A"})
        parent_b = self.service.create_person({"full_name": "Törléspróba szülő B"})
        union = self.service.create_union({"partner1_id": parent_a["id"], "partner2_id": parent_b["id"], "status": "partner"})
        self.service.add_unknown_parent_slot({"expected_workspace_revision": self.service.get_tree_snapshot()["workspace_revision"], "child_id": child["id"], "union_id": union["id"], "relation_type": "adoptive"})
        self.service.add_unknown_parent_slot({"expected_workspace_revision": self.service.get_tree_snapshot()["workspace_revision"], "child_id": child["id"], "relation_type": "adoptive"})

        # Recreate the v4 index/state to verify that the v5 migration removes
        # the collision-prone constraint before a union deletion is attempted.
        conn = connect_sqlite(self.service.db_path)
        try:
            conn.execute(
                "CREATE UNIQUE INDEX idx_unknown_parent_slots_unlinked_type "
                "ON unknown_parent_slots(child_id, relation_type) WHERE union_id IS NULL;"
            )
            conn.execute("DELETE FROM schema_migrations WHERE version = 5;")
            conn.execute("PRAGMA user_version = 4;")
            conn.commit()
            self.assertEqual(ensure_schema(conn), CURRENT_SCHEMA_VERSION)
        finally:
            conn.close()

        self.service.delete_union(union["id"])

        # Deleting a sole partner also deletes its one-person union and must
        # safely unlink slots without violating the former v4 unique index.
        sole_parent = self.service.create_person({"full_name": "Egyedüli partner"})
        sole_union = self.service.create_union({
            "partner1_id": sole_parent["id"], "partner2_id": None, "status": "partner"
        })
        self.service.add_unknown_parent_slot({"expected_workspace_revision": self.service.get_tree_snapshot()["workspace_revision"],
            "child_id": child["id"], "union_id": sole_union["id"], "relation_type": "foster"
        })
        self.service.add_unknown_parent_slot({"expected_workspace_revision": self.service.get_tree_snapshot()["workspace_revision"], "child_id": child["id"], "relation_type": "foster"})
        self.service.delete_person(sole_parent["id"])

        slots = self.service.get_tree_snapshot()["unknown_parent_slots"]
        self.assertEqual(len(slots), 4)
        self.assertTrue(all(slot["union_id"] is None for slot in slots))
        conn = connect_sqlite(self.service.db_path)
        try:
            self.assertEqual(conn.execute("PRAGMA integrity_check;").fetchone()[0], "ok")
            self.assertEqual(conn.execute("PRAGMA foreign_key_check;").fetchall(), [])
            indexes = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index';").fetchall()}
            self.assertNotIn("idx_unknown_parent_slots_unlinked_type", indexes)
        finally:
            conn.close()

    def test_unknown_parent_union_accepts_known_parent_link_without_union_id(self) -> None:
        child = self.service.create_person({"full_name": "Ismert szülős gyermek"})
        parent_a = self.service.create_person({"full_name": "Ismert szülő"})
        parent_b = self.service.create_person({"full_name": "Másik partner"})
        union = self.service.create_union({"partner1_id": parent_a["id"], "partner2_id": parent_b["id"], "status": "partner"})
        self.service.add_parent_child({"child_id": child["id"], "parent_id": parent_a["id"], "relation_type": "biological"})
        slot = self.service.add_unknown_parent_slot({"expected_workspace_revision": self.service.get_tree_snapshot()["workspace_revision"], "child_id": child["id"], "union_id": union["id"], "relation_type": "adoptive"})
        self.assertEqual(slot["union_id"], union["id"])

    def test_resolve_unknown_slot_rejects_existing_parent_without_overwrite(self) -> None:
        child = self.service.create_person({"full_name": "Kapcsolatot őrző gyermek"})
        parent = self.service.create_person({"full_name": "Már ismert szülő"})
        self.service.add_parent_child({"child_id": child["id"], "parent_id": parent["id"], "relation_type": "adoptive"})
        slot = self.service.add_unknown_parent_slot({"expected_workspace_revision": self.service.get_tree_snapshot()["workspace_revision"], "child_id": child["id"], "relation_type": "biological"})
        with self.assertRaises(ConflictError):
            self.service.resolve_unknown_parent_slot(slot["id"], {"expected_workspace_revision": self.service.get_tree_snapshot()["workspace_revision"], "parent_id": parent["id"]})
        snapshot = self.service.get_tree_snapshot()
        relation = next(row for row in snapshot["parent_child"] if row["parent_id"] == parent["id"])
        self.assertEqual(relation["relation_type"], "adoptive")
        self.assertEqual(len(snapshot["unknown_parent_slots"]), 1)

    def test_parentless_unknown_gedcom_family_rejects_unpreserved_metadata(self) -> None:
        raw = (
            GEDCOM_HEADER
            + "0 @I1@ INDI\n1 NAME Child /Example/\n"
            + "0 @F1@ FAM\n1 _UNKPS Y\n2 CHIL @I1@\n"
            + "1 NOTE Do not silently drop this note\n0 TRLR\n"
        ).encode("utf-8")
        with self.assertRaises(PackageError) as ctx:
            parse_gedcom_bytes(raw)
        self.assertEqual(ctx.exception.code, "UNSUPPORTED_UNKNOWN_PARENT_METADATA")

    def test_backend_rejects_database_schema_newer_than_supported(self) -> None:
        conn = connect_sqlite(self.service.db_path)
        try:
            ensure_schema(conn)
            conn.execute("INSERT INTO schema_migrations (version, name, applied_at) VALUES (999, 'future', '2026-01-01T00:00:00Z');")
            conn.commit()
            with self.assertRaisesRegex(sqlite3.DatabaseError, "UNSUPPORTED_SCHEMA_VERSION"):
                ensure_schema(conn)
        finally:
            conn.close()

    def test_partnered_family_non_y_unkp_remains_opaque_metadata(self) -> None:
        raw = (
            GEDCOM_HEADER
            + "0 @I1@ INDI\n1 NAME Parent /Example/\n1 SEX M\n"
            + "0 @I2@ INDI\n1 NAME Child /Example/\n"
            + "0 @F1@ FAM\n1 HUSB @I1@\n1 CHIL @I2@\n1 _UNKP N\n0 TRLR\n"
        ).encode("utf-8")
        imported = FamilyTreeService(Path(self.tmp.name) / "opaque-unkp")
        imported.import_gedcom(raw)
        self.assertEqual(imported.get_tree_snapshot()["unknown_parent_slots"], [])
        self.assertIn("1 _UNKP N", imported.export_gedcom())


    def test_gedcom_famc_metadata_survives_synthetic_single_parent_family(self) -> None:
        gedcom = (
            GEDCOM_HEADER
            + "0 @I1@ INDI\n1 NAME /Szülő/ A\n1 FAMS @F1@\n2 NOTE Eredeti szülői családi metaadat\n"
            + "0 @I2@ INDI\n1 NAME /Szülő/ B\n"
            + "0 @I3@ INDI\n1 NAME /Gyermek/ C\n"
            + "1 FAMC @F1@\n2 NOTE Eredeti kutatási megjegyzés\n"
            + "0 @F1@ FAM\n1 HUSB @I1@\n1 WIFE @I2@\n1 CHIL @I3@\n"
            + "0 TRLR\n"
        )
        self.service.import_gedcom(gedcom.encode("utf-8"))
        snapshot = self.service.get_tree_snapshot()
        child = next(person for person in snapshot["persons"] if person["full_name"] == "Gyermek C")
        parent_b = next(person for person in snapshot["persons"] if person["full_name"] == "Szülő B")
        self.service.delete_parent_child(child["id"], parent_b["id"])

        exported = self.service.export_gedcom()
        self.assertIn("Eredeti kutatási megjegyzés", exported)
        self.assertEqual(exported.count("1 FAMC "), 1)
        child_record = next(
            record for record in exported.split("0 @")[1:]
            if " INDI\n" in record and "NAME /Gyermek/ C" in record
        )
        famc_match = re.search(r"^1 FAMC (@[^@]+@)$", child_record, re.MULTILINE)
        self.assertIsNotNone(famc_match)
        synthetic_family_xref = famc_match.group(1)
        parent_record = next(
            record for record in exported.split("0 @")[1:]
            if " INDI\n" in record and "NAME /Szülő/ A" in record
        )
        self.assertIn(
            f"1 FAMS {synthetic_family_xref}\n2 NOTE Eredeti szülői családi metaadat",
            parent_record,
        )
        child_family = next(
            record for record in exported.split("0 @")[1:]
            if " FAM\n" in record and f"1 CHIL @I3@" in record
        )
        self.assertIn("1 HUSB @I1@", child_family)
        self.assertNotIn("1 WIFE @I2@", child_family)

    def test_relation_only_provenance_ignores_earlier_placeholder_family(self) -> None:
        gedcom = (
            GEDCOM_HEADER
            + "0 @I1@ INDI\n1 NAME /Szülő/ A\n"
            + "1 FAMS @F1@\n2 NOTE Placeholder szülői metaadat\n"
            + "1 FAMS @F2@\n2 NOTE Elfogadott szülői metaadat\n"
            + "0 @I2@ INDI\n1 NAME /Gyermek/ B\n"
            + "1 FAMC @F1@\n2 NOTE Placeholder gyermeki metaadat\n"
            + "1 FAMC @F2@\n2 NOTE Elfogadott gyermeki metaadat\n"
            + "0 @F1@ FAM\n1 HUSB @I1@\n"
            + "1 CHIL @I2@\n2 _UNKP Y\n"
            + "1 _FTREE_LINK_ONLY 2\n"
            + "0 @F2@ FAM\n1 HUSB @I1@\n"
            + "1 CHIL @I2@\n2 _PEDI biological\n"
            + "1 _FTREE_LINK_ONLY 2\n"
            + "0 TRLR\n"
        )
        imported = FamilyTreeService(Path(self.tmp.name) / "relation-only-placeholder-provenance")
        imported.import_gedcom(gedcom.encode("utf-8"))
        exported = imported.export_gedcom()

        child_record = next(
            record for record in exported.split("0 @")[1:]
            if " INDI\n" in record and "NAME /Gyermek/ B" in record
        )
        famc_match = re.search(r"^1 FAMC (@[^@]+@)$", child_record, re.MULTILINE)
        self.assertIsNotNone(famc_match)
        synthetic_family_xref = famc_match.group(1)
        parent_record = next(
            record for record in exported.split("0 @")[1:]
            if " INDI\n" in record and "NAME /Szülő/ A" in record
        )
        self.assertIn(
            f"1 FAMS {synthetic_family_xref}\n2 NOTE Elfogadott szülői metaadat",
            parent_record,
        )
        self.assertNotIn(
            f"1 FAMS {synthetic_family_xref}\n2 NOTE Placeholder szülői metaadat",
            parent_record,
        )
        self.assertIn("Elfogadott gyermeki metaadat", child_record)
        self.assertNotIn("Placeholder gyermeki metaadat", child_record)

    def test_relation_only_famc_metadata_survives_without_reciprocal_fams(self) -> None:
        gedcom = (
            GEDCOM_HEADER
            + "0 @I1@ INDI\n1 NAME /Szülő/ A\n"
            + "0 @I2@ INDI\n1 NAME /Gyermek/ B\n1 FAMC @F1@\n2 NOTE Egyoldalú FAMC metaadat\n"
            + "0 @F1@ FAM\n1 HUSB @I1@\n1 CHIL @I2@\n2 _PEDI biological\n"
            + "1 _FTREE_LINK_ONLY 2\n0 TRLR\n"
        )
        imported = FamilyTreeService(Path(self.tmp.name) / "relation-only-famc-one-sided")
        imported.import_gedcom(gedcom.encode("utf-8"))
        exported = imported.export_gedcom()
        self.assertIn("Egyoldalú FAMC metaadat", exported)
        self.assertIn("1 _FTREE_LINK_ONLY 2", exported)

    def test_relation_only_multiple_families_sharing_parent_keep_distinct_metadata(self) -> None:
        gedcom = (
            GEDCOM_HEADER
            + "0 @I1@ INDI\n1 NAME /Közös/ Szülő\n"
            + "1 FAMS @F1@\n2 NOTE Szülői metaadat A\n"
            + "1 FAMS @F2@\n2 NOTE Szülői metaadat B\n"
            + "0 @I2@ INDI\n1 NAME /Első/ Gyermek\n"
            + "1 FAMC @F1@\n2 NOTE Gyermeki metaadat A\n"
            + "0 @I3@ INDI\n1 NAME /Második/ Gyermek\n"
            + "1 FAMC @F2@\n2 NOTE Gyermeki metaadat B\n"
            + "0 @F1@ FAM\n1 HUSB @I1@\n1 CHIL @I2@\n"
            + "2 _PEDI biological\n1 _FTREE_LINK_ONLY 2\n"
            + "0 @F2@ FAM\n1 HUSB @I1@\n1 CHIL @I3@\n"
            + "2 _PEDI adoptive\n1 _FTREE_LINK_ONLY 2\n"
            + "0 TRLR\n"
        )
        imported = FamilyTreeService(Path(self.tmp.name) / "relation-only-shared-parent")
        imported.import_gedcom(gedcom.encode("utf-8"))
        exported = imported.export_gedcom()

        def child_family_xref(name_line: str) -> str:
            record = next(
                item for item in exported.split("0 @")[1:]
                if " INDI\n" in item and name_line in item
            )
            match = re.search(r"^1 FAMC (@[^@]+@)$", record, re.MULTILINE)
            self.assertIsNotNone(match)
            return match.group(1)

        first_xref = child_family_xref("NAME /Első/ Gyermek")
        second_xref = child_family_xref("NAME /Második/ Gyermek")
        self.assertNotEqual(first_xref, second_xref)

        parent_record = next(
            item for item in exported.split("0 @")[1:]
            if " INDI\n" in item and "Közös/ Szülő" in item
        )
        self.assertIn(
            f"1 FAMS {first_xref}\n2 NOTE Szülői metaadat A",
            parent_record,
        )
        self.assertIn(
            f"1 FAMS {second_xref}\n2 NOTE Szülői metaadat B",
            parent_record,
        )

        restored = FamilyTreeService(Path(self.tmp.name) / "relation-only-shared-parent-roundtrip")
        restored.import_gedcom(exported.encode("utf-8"))
        roundtrip = restored.export_gedcom()
        self.assertIn("Gyermeki metaadat A", roundtrip)
        self.assertIn("Gyermeki metaadat B", roundtrip)
        self.assertIn("Szülői metaadat A", roundtrip)
        self.assertIn("Szülői metaadat B", roundtrip)

    def test_gedcom_relation_only_marker_rejects_nested_metadata_before_swap(self) -> None:
        before = self.service.get_tree_snapshot()
        gedcom = (
            GEDCOM_HEADER
            + "0 @I1@ INDI\n1 NAME /Szülő/ A\n"
            + "0 @I2@ INDI\n1 NAME /Gyermek/ B\n"
            + "0 @F1@ FAM\n1 HUSB @I1@\n1 CHIL @I2@\n"
            + "1 _FTREE_LINK_ONLY 2\n2 NOTE Ne veszítsd el\n"
            + "0 TRLR\n"
        )
        with self.assertRaises(PackageError) as ctx:
            self.service.import_gedcom(gedcom.encode("utf-8"))
        self.assertEqual(ctx.exception.code, "INVALID_GEDCOM_FAMILY")
        self.assertEqual(self.service.get_tree_snapshot(), before)

    def test_gedcom_empty_unknown_parent_marker_is_consumed(self) -> None:
        gedcom = (
            GEDCOM_HEADER
            + "0 @I1@ INDI\n1 NAME /Szülő/ A\n"
            + "0 @I2@ INDI\n1 NAME /Partner/ B\n"
            + "0 @I3@ INDI\n1 NAME /Gyermek/ C\n"
            + "0 @F1@ FAM\n1 HUSB @I1@\n1 WIFE @I2@\n1 CHIL @I3@\n"
            + "1 _UNKPS Y\n"
            + "0 TRLR\n"
        )
        self.service.import_gedcom(gedcom.encode("utf-8"))
        snapshot = self.service.get_tree_snapshot()
        union_id = snapshot["unions"][0]["id"]
        child = next(person for person in snapshot["persons"] if person["full_name"] == "Gyermek C")
        self.service.add_unknown_parent_slot({"expected_workspace_revision": self.service.get_tree_snapshot()["workspace_revision"],
            "child_id": child["id"], "union_id": union_id, "relation_type": "adoptive"
        })
        exported = self.service.export_gedcom()
        self.assertEqual(exported.count("1 _UNKPS Y"), 1)
        restored = FamilyTreeService(Path(self.tmp.name) / "empty-marker-restored")
        restored.import_gedcom(exported.encode("utf-8"))
        self.assertEqual(len(restored.get_tree_snapshot()["unknown_parent_slots"]), 1)

class WorkspaceAtomicityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "workspace"
        self.service = FamilyTreeService(self.root)
        self.person = self.service.create_person({"full_name": "Régi családfa"})
        self.avatar = self.service.upload_person_avatar(self.person["id"], TINY_PNG)["person"][
            "avatar_path"
        ]
        self.avatar_bytes = (self.root / self.avatar).read_bytes()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_package_export_rejects_tombstone_media_when_media_directory_is_missing(self) -> None:
        self.service.delete_person(self.person["id"])
        shutil.rmtree(self.root / "media")
        output = Path(self.tmp.name) / "existing-backup.ftree"
        sentinel = b"previous valid backup"
        output.write_bytes(sentinel)

        with self.assertRaises(PackageError) as ctx:
            export_ftree_package(self.root, output)

        self.assertEqual(ctx.exception.code, "MISSING_TOMBSTONE_MEDIA")
        self.assertEqual(output.read_bytes(), sentinel)

    def _workspace_state(self, service: FamilyTreeService | None = None) -> tuple:
        current = service or self.service
        snapshot = current.get_tree_snapshot()
        media = current.workspace_dir / "media"
        media_files = {
            path.relative_to(current.workspace_dir).as_posix(): path.read_bytes()
            for path in media.rglob("*")
            if path.is_file()
        }
        return (
            snapshot["persons"],
            snapshot["unions"],
            snapshot["parent_child"],
            (current.workspace_dir / "meta.json").read_bytes(),
            media_files,
            snapshot["undo"],
        )

    def test_gedcom_note_pointers_are_rejected_but_escaped_literals_are_importable(self) -> None:
        original_state = self._workspace_state()
        invalid_notes = {
            "person": "0 @I1@ INDI\n1 NAME /Személy/ Teszt\n1 NOTE @N1@\n",
            "family": (
                "0 @I1@ INDI\n1 NAME /Személy/ Teszt\n"
                "0 @F1@ FAM\n1 NOTE @N1@\n"
            ),
            "source": (
                "0 @S1@ SOUR\n1 TITL Forrás\n1 NOTE @N1@\n"
                "0 @I1@ INDI\n1 NAME /Személy/ Teszt\n"
            ),
        }
        for label, records in invalid_notes.items():
            with self.subTest(record=label):
                with self.assertRaises(PackageError) as ctx:
                    self.service.import_gedcom(
                        f"{GEDCOM_HEADER}{records}0 TRLR\n".encode("utf-8")
                    )
                self.assertEqual(ctx.exception.code, "UNSUPPORTED_GEDCOM_RECORD")
                self.assertEqual(self._workspace_state(), original_state)

        tree_name = parse_gedcom_bytes(
            (
                f"{GEDCOM_HEADER}1 NOTE @Family@\n"
                "0 @I1@ INDI\n1 NAME /Személy/ Teszt\n0 TRLR\n"
            ).encode("utf-8")
        ).tree_name
        self.assertEqual(tree_name, "@Family@")
        literal_note = parse_gedcom_bytes(
            (
                f"{GEDCOM_HEADER}"
                "0 @I1@ INDI\n1 NAME /Személy/ Teszt\n1 NOTE @@Archive@@\n0 TRLR\n"
            ).encode("utf-8")
        )
        self.assertEqual(literal_note.persons[0]["notes"], "@Archive@")

    def _valid_gedcom(self) -> bytes:
        return (
            GEDCOM_HEADER +
            "0 @I1@ INDI\n1 NAME /Új/ Személy\n"
            "0 TRLR\n"
        ).encode("utf-8")

    def _package_with_person(self, name: str, archive: Path) -> None:
        source = FamilyTreeService(Path(self.tmp.name) / f"source-{name}")
        source.create_person({"full_name": name})
        source.export_package(archive)

    def _assert_checksums_match(self, service: FamilyTreeService) -> None:
        metadata = json.loads((service.workspace_dir / "meta.json").read_text(encoding="utf-8"))
        checksums = metadata["checksums"]
        self.assertIn("family.db", checksums)
        conn = sqlite3.connect(service.workspace_dir / "family.db")
        try:
            referenced_media = {
                str(row[0]).lstrip("/")
                for row in conn.execute(
                    "SELECT DISTINCT avatar_path FROM persons WHERE avatar_path != '';"
                )
            }
        finally:
            conn.close()
        self.assertTrue(referenced_media.issubset(checksums))
        for relative, expected in metadata["checksums"].items():
            path = service.workspace_dir / relative
            self.assertEqual(
                hashlib.sha256(path.read_bytes()).hexdigest(),
                expected,
                relative,
            )

    def test_strict_gedcom_validation_preserves_existing_workspace(self) -> None:
        original_state = self._workspace_state()
        invalid_files = {
            "missing trailer": (
                GEDCOM_HEADER + "0 @I1@ INDI\n1 NAME /Új/ Személy\n"
            ),
            "malformed line": (
                GEDCOM_HEADER + "bad record\n"
                "0 @I1@ INDI\n1 NAME /Új/ Személy\n0 TRLR\n"
            ),
            "duplicate xref": (
                GEDCOM_HEADER +
                "0 @I1@ INDI\n1 NAME /Első/ Személy\n"
                "0 @I1@ INDI\n1 NAME /Második/ Személy\n0 TRLR\n"
            ),
            "unresolved family person": (
                GEDCOM_HEADER +
                "0 @I1@ INDI\n1 NAME /Szülő/ Személy\n"
                "0 @F1@ FAM\n1 HUSB @I404@\n0 TRLR\n"
            ),
            "contradictory family membership": (
                GEDCOM_HEADER +
                "0 @I1@ INDI\n1 NAME /Szülő/ Személy\n"
                "0 @I2@ INDI\n1 NAME /Gyermek/ Személy\n1 FAMC @F1@\n"
                "0 @F1@ FAM\n1 HUSB @I1@\n0 TRLR\n"
            ),
            "unsupported nested media": (
                GEDCOM_HEADER +
                "0 @I1@ INDI\n1 NAME /Személy/ Teszt\n"
                "1 OBJE\n2 FILE portrait.jpg\n0 TRLR\n"
            ),
            "unsupported note record": (
                GEDCOM_HEADER +
                "0 @I1@ INDI\n1 NAME /Személy/ Teszt\n1 NOTE @N404@\n"
                "0 @N404@ NOTE External note\n0 TRLR\n"
            ),
            "invalid event date": (
                GEDCOM_HEADER +
                "0 @I1@ INDI\n1 NAME /Személy/ Teszt\n"
                "1 BIRT\n2 DATE 31 FEB 1900\n0 TRLR\n"
            ),
            "invalid gender": (
                GEDCOM_HEADER +
                "0 @I1@ INDI\n1 NAME /Személy/ Teszt\n1 SEX INVALID\n0 TRLR\n"
            ),
            "invalid union status": (
                GEDCOM_HEADER +
                "0 @I1@ INDI\n1 NAME /Szülő/ Teszt\n"
                "0 @F1@ FAM\n1 HUSB @I1@\n1 _USTAT unknown-status\n0 TRLR\n"
            ),
            "invalid child relationship": (
                GEDCOM_HEADER +
                "0 @I1@ INDI\n1 NAME /Szülő/ Teszt\n"
                "0 @I2@ INDI\n1 NAME /Gyermek/ Teszt\n"
                "0 @F1@ FAM\n1 HUSB @I1@\n1 CHIL @I2@\n2 _PEDI unknown\n0 TRLR\n"
            ),
        }
        for label, content in invalid_files.items():
            with self.subTest(label=label):
                with self.assertRaises(PackageError):
                    self.service.import_gedcom(content.encode("utf-8"))
                self.assertEqual(self._workspace_state(), original_state)

    def test_incomplete_rollback_backup_does_not_delete_active_generation(self) -> None:
        db_before = (self.root / "family.db").read_bytes()
        meta_before = (self.root / "meta.json").read_bytes()
        media_before = {
            path.relative_to(self.root / "media").as_posix(): path.read_bytes()
            for path in (self.root / "media").rglob("*")
            if path.is_file()
        }
        transaction_id = "1" * 32
        transaction_old = self.root / f".workspace-txn-{transaction_id}" / "old"
        transaction_old.mkdir(parents=True)
        (self.root / ".workspace-journal.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "transaction_id": transaction_id,
                    "phase": "prepared",
                    "old_present": {
                        "family.db": True,
                        "meta.json": True,
                        "media": True,
                    },
                }
            ),
            encoding="utf-8",
        )

        with self.assertRaises(WorkspaceRecoveryError):
            FamilyTreeService(self.root)

        self.assertEqual((self.root / "family.db").read_bytes(), db_before)
        self.assertEqual((self.root / "meta.json").read_bytes(), meta_before)
        self.assertEqual(
            {
                path.relative_to(self.root / "media").as_posix(): path.read_bytes()
                for path in (self.root / "media").rglob("*")
                if path.is_file()
            },
            media_before,
        )
        self.assertTrue((self.root / ".workspace-journal.json").is_file())

    def test_staged_media_symlink_is_rejected_without_touching_target(self) -> None:
        staged = Path(self.tmp.name) / "symlinked-stage"
        FamilyTreeService(staged)
        outside = Path(self.tmp.name) / "outside-media"
        outside.mkdir()
        sentinel = outside / "keep.txt"
        sentinel.write_text("unchanged", encoding="utf-8")
        media_root = staged / "media"
        (media_root / "avatars").rmdir()
        media_root.rmdir()
        try:
            media_root.symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Directory symlink creation is unavailable: {exc}")

        with self.assertRaises(PackageError):
            finalize_workspace(staged)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "unchanged")

    def test_gedcom_staging_and_post_swap_failures_restore_old_generation(self) -> None:
        original_state = self._workspace_state()
        with mock.patch.object(
            FamilyRepository, "create_person", side_effect=OSError("staged insert failed")
        ):
            with self.assertRaises(OSError):
                self.service.import_gedcom(self._valid_gedcom())
        self.assertEqual(self._workspace_state(), original_state)

        install = workspace_ops._install_path

        def fail_after_database_install(source: Path, destination: Path, previous: Path) -> None:
            install(source, destination, previous)
            if destination.name == "family.db":
                raise OSError("injected post-database failure")

        with mock.patch.object(
            workspace_ops, "_install_path", side_effect=fail_after_database_install
        ):
            with self.assertRaises(WorkspaceSwapError):
                self.service.import_gedcom(self._valid_gedcom())
        self.assertEqual(self._workspace_state(), original_state)
        self.assertFalse((self.root / ".workspace-journal.json").exists())

    def test_ftree_failed_swap_preserves_committed_wal_data(self) -> None:
        archive = Path(self.tmp.name) / "replacement.ftree"
        self._package_with_person("Új csomag", archive)

        held_connection = connect_sqlite(self.root / "family.db")
        FamilyRepository(held_connection).create_person(full_name="WAL-ban commitolt adat")
        before = self._workspace_state()
        wal_path = self.root / "family.db-wal"
        self.assertTrue(wal_path.is_file())
        self.assertGreater(wal_path.stat().st_size, 0)

        def snapshot_active_files() -> dict[str, bytes]:
            candidates = [
                self.root / "family.db",
                self.root / "family.db-wal",
                self.root / "family.db-shm",
                self.root / "meta.json",
                *(self.root / "media").rglob("*"),
            ]
            return {
                path.relative_to(self.root).as_posix(): path.read_bytes()
                for path in candidates
                if path.is_file()
            }

        files_before_rejected_swap = snapshot_active_files()
        try:
            with self.assertRaises(WorkspaceSwapError):
                self.service.import_package(archive)
            self.assertEqual(snapshot_active_files(), files_before_rejected_swap)
        finally:
            held_connection.close()

        install = workspace_ops._install_path

        def fail_after_database_install(source: Path, destination: Path, previous: Path) -> None:
            install(source, destination, previous)
            if destination.name == "family.db":
                raise OSError("injected metadata boundary failure")

        with mock.patch.object(
            workspace_ops, "_install_path", side_effect=fail_after_database_install
        ):
            with self.assertRaises(WorkspaceSwapError):
                self.service.import_package(archive)

        after = self._workspace_state()
        self.assertEqual(after, before)
        self.assertIn("WAL-ban commitolt adat", {row["full_name"] for row in after[0]})

    def test_ftree_export_snapshots_committed_wal_without_mutating_source(self) -> None:
        held_connection = connect_sqlite(self.root / "family.db")
        FamilyRepository(held_connection).create_person(full_name="Exportált WAL-rekord")
        wal_path = self.root / "family.db-wal"
        wal_before = wal_path.read_bytes()
        archive = Path(self.tmp.name) / "wal-snapshot.ftree"
        try:
            self.service.export_package(archive)
            self.assertEqual(wal_path.read_bytes(), wal_before)
        finally:
            held_connection.close()

        imported = FamilyTreeService(Path(self.tmp.name) / "wal-import")
        imported.import_package(archive)
        self.assertIn(
            "Exportált WAL-rekord",
            {person["full_name"] for person in imported.get_tree_snapshot()["persons"]},
        )

    def test_non_string_and_corrupt_journal_phases_are_rejected_without_cleanup(self) -> None:
        for phase in (None, 42, [], {}, "unknown"):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as tmp_dir:
                root = Path(tmp_dir) / "workspace"
                root.mkdir()
                journal = root / ".workspace-journal.json"
                value = {
                    "version": 1,
                    "transaction_id": "1" * 32,
                    "phase": phase,
                    "old_present": {
                        "family.db": False,
                        "meta.json": False,
                        "media": False,
                    },
                }
                journal.write_text(json.dumps(value), encoding="utf-8")
                with self.assertRaises(WorkspaceRecoveryError):
                    FamilyTreeService(root)
                self.assertTrue(journal.is_file())

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir) / "workspace"
            root.mkdir()
            journal = root / ".workspace-journal.json"
            journal.write_bytes(b"\xff")
            with self.assertRaises(WorkspaceRecoveryError):
                FamilyTreeService(root)
            self.assertEqual(journal.read_bytes(), b"\xff")

        for phase in ("prepared", "committed"):
            with self.subTest(valid_phase=phase), tempfile.TemporaryDirectory() as tmp_dir:
                root = Path(tmp_dir)
                journal = root / ".workspace-journal.json"
                journal.write_text(
                    json.dumps({"version": 1, "transaction_id": "2" * 32, "phase": phase}),
                    encoding="utf-8",
                )
                self.assertEqual(workspace_ops._read_journal(root)["phase"], phase)

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            journal = root / ".workspace-journal.json"
            journal.write_text(
                json.dumps({"version": 1, "transaction_id": "3" * 32}),
                encoding="utf-8",
            )
            with self.assertRaises(WorkspaceRecoveryError):
                workspace_ops._read_journal(root)
            self.assertTrue(journal.is_file())

    def test_workspace_swap_preparation_failure_never_restores_live_files(self) -> None:
        old_state = self._workspace_state()
        staged = Path(self.tmp.name) / "preparation-failure"
        incoming = FamilyTreeService(staged)
        incoming.create_person({"full_name": "Előkészített generáció"})
        finalize_workspace(staged)
        write_journal = workspace_ops._write_json_durable
        cleanup = workspace_ops._cleanup_transaction

        def fail_root_journal(path: Path, value: dict[str, object]) -> None:
            if path.resolve() == (self.root / ".workspace-journal.json").resolve():
                raise OSError("journal preparation failed")
            write_journal(path, value)

        def verify_no_install_state(root: Path, journal: dict[str, object]) -> None:
            manifest = json.loads(
                (workspace_ops._transaction_root(root, journal) / "journal.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertTrue(manifest["rollback_complete"])
            self.assertFalse((root / ".workspace-journal.json").exists())
            cleanup(root, journal)

        with mock.patch.object(
            workspace_ops, "_write_json_durable", side_effect=fail_root_journal
        ), mock.patch.object(
            workspace_ops, "_cleanup_transaction", side_effect=verify_no_install_state
        ):
            with self.assertRaises(WorkspaceSwapError):
                workspace_ops.replace_workspace(self.root, staged)
        self.assertEqual(self._workspace_state(), old_state)
        self.assertFalse((self.root / ".workspace-journal.json").exists())
        self.assertFalse(list(self.root.glob(".workspace-txn-*")))

    def test_no_install_manifest_update_failure_leaves_old_workspace_recoverable(self) -> None:
        old_state = self._workspace_state()
        staged = Path(self.tmp.name) / "no-install-manifest-failure"
        incoming = FamilyTreeService(staged)
        incoming.create_person({"full_name": "Új, még nem telepített fa"})
        finalize_workspace(staged)
        write_json = workspace_ops._write_json_durable
        write_transaction_journal = workspace_ops._write_transaction_journal

        def fail_root_journal(path: Path, value: dict[str, object]) -> None:
            if path.resolve() == (self.root / ".workspace-journal.json").resolve():
                raise OSError("root journal write failed")
            write_json(path, value)

        def fail_no_install_manifest(transaction: Path, journal: dict[str, object]) -> None:
            if journal.get("rollback_complete"):
                raise OSError("no-install manifest update failed")
            write_transaction_journal(transaction, journal)

        with mock.patch.object(
            workspace_ops, "_write_json_durable", side_effect=fail_root_journal
        ), mock.patch.object(
            workspace_ops, "_write_transaction_journal", side_effect=fail_no_install_manifest
        ):
            with self.assertRaisesRegex(OSError, "no-install manifest update failed"):
                workspace_ops.replace_workspace(self.root, staged)

        self.assertTrue(list(self.root.glob(".workspace-txn-*/journal.json")))
        self.assertEqual(self._workspace_state(), old_state)
        recovered = FamilyTreeService(self.root)
        self.assertEqual(
            [person["full_name"] for person in recovered.get_tree_snapshot()["persons"]],
            [person["full_name"] for person in old_state[0]],
        )
        self.assertEqual(self._workspace_state(), old_state)
        self.assertFalse(list(self.root.glob(".workspace-txn-*")))

    def test_no_install_manifest_fsync_failure_recovers_without_replacing_live_files(self) -> None:
        old_state = self._workspace_state()
        staged = Path(self.tmp.name) / "no-install-fsync-failure"
        incoming = FamilyTreeService(staged)
        incoming.create_person({"full_name": "Új, fsync nélkül"})
        finalize_workspace(staged)
        write_json = workspace_ops._write_json_durable
        write_transaction_journal = workspace_ops._write_transaction_journal

        def fail_root_journal(path: Path, value: dict[str, object]) -> None:
            if path.resolve() == (self.root / ".workspace-journal.json").resolve():
                raise OSError("root journal write failed")
            write_json(path, value)

        def fail_marker_fsync(transaction: Path, journal: dict[str, object]) -> None:
            if journal.get("rollback_complete"):
                with mock.patch.object(
                    workspace_ops, "_fsync_directory", side_effect=OSError("marker fsync failed")
                ):
                    write_transaction_journal(transaction, journal)
                return
            write_transaction_journal(transaction, journal)

        with mock.patch.object(
            workspace_ops, "_write_json_durable", side_effect=fail_root_journal
        ), mock.patch.object(
            workspace_ops, "_write_transaction_journal", side_effect=fail_marker_fsync
        ):
            with self.assertRaisesRegex(OSError, "marker fsync failed"):
                workspace_ops.replace_workspace(self.root, staged)

        manifest_path = next(self.root.glob(".workspace-txn-*/journal.json"))
        self.assertTrue(json.loads(manifest_path.read_text(encoding="utf-8"))["rollback_complete"])
        self.assertEqual(self._workspace_state(), old_state)
        recovered = FamilyTreeService(self.root)
        self.assertEqual(
            [person["full_name"] for person in recovered.get_tree_snapshot()["persons"]],
            [person["full_name"] for person in old_state[0]],
        )
        self.assertEqual(self._workspace_state(), old_state)
        self.assertFalse(list(self.root.glob(".workspace-txn-*")))

    def test_no_install_manifest_marker_overrides_stale_root_journal(self) -> None:
        old_state = self._workspace_state()
        staged = Path(self.tmp.name) / "no-install-stale-root"
        incoming = FamilyTreeService(staged)
        incoming.create_person({"full_name": "Új, stale journal"})
        finalize_workspace(staged)
        write_json = workspace_ops._write_json_durable
        root_journal = (self.root / ".workspace-journal.json").resolve()
        root_journal_calls = 0

        def persist_then_fail_root_journal(path: Path, value: dict[str, object]) -> None:
            nonlocal root_journal_calls
            if path.resolve() == root_journal:
                root_journal_calls += 1
                if root_journal_calls == 1:
                    write_json(path, value)
                    raise OSError("root journal directory sync failed")
                raise OSError("no-install root marker update failed")
            write_json(path, value)

        with mock.patch.object(
            workspace_ops, "_write_json_durable", side_effect=persist_then_fail_root_journal
        ):
            with self.assertRaisesRegex(OSError, "no-install root marker update failed"):
                workspace_ops.replace_workspace(self.root, staged)

        root_value = json.loads(root_journal.read_text(encoding="utf-8"))
        transaction_journals = list(self.root.glob(".workspace-txn-*/journal.json"))
        self.assertEqual(len(transaction_journals), 1)
        transaction_value = json.loads(transaction_journals[0].read_text(encoding="utf-8"))
        self.assertFalse(root_value.get("rollback_complete", False))
        self.assertTrue(transaction_value["rollback_complete"])

        recovered = FamilyTreeService(self.root)
        self.assertEqual(
            [person["full_name"] for person in recovered.get_tree_snapshot()["persons"]],
            [person["full_name"] for person in old_state[0]],
        )
        self.assertEqual(self._workspace_state(), old_state)
        self.assertFalse(list(self.root.glob(".workspace-txn-*")))

    def test_partial_no_install_transaction_cleanup_does_not_restore_live_files(self) -> None:
        old_state = self._workspace_state()
        staged = Path(self.tmp.name) / "no-install-partial-cleanup"
        incoming = FamilyTreeService(staged)
        incoming.create_person({"full_name": "Új, részlegesen törölt tranzakció"})
        finalize_workspace(staged)
        write_json = workspace_ops._write_json_durable
        original_rmtree = workspace_ops.shutil.rmtree

        def fail_root_journal(path: Path, value: dict[str, object]) -> None:
            if path.resolve() == (self.root / ".workspace-journal.json").resolve():
                raise OSError("root journal write failed")
            write_json(path, value)

        def partially_remove_transaction(path: Path, *args, **kwargs) -> None:
            if path.name.startswith(".workspace-txn-"):
                original_rmtree(path / "new")
                raise OSError("partial no-install transaction cleanup")
            original_rmtree(path, *args, **kwargs)

        with mock.patch.object(
            workspace_ops, "_write_json_durable", side_effect=fail_root_journal
        ), mock.patch.object(
            workspace_ops.shutil, "rmtree", side_effect=partially_remove_transaction
        ):
            with self.assertRaisesRegex(OSError, "partial no-install transaction cleanup"):
                workspace_ops.replace_workspace(self.root, staged)

        transaction = next(self.root.glob(".workspace-txn-*"))
        self.assertFalse((transaction / "new").exists())
        self.assertTrue(
            json.loads((transaction / "journal.json").read_text(encoding="utf-8"))[
                "rollback_complete"
            ]
        )
        self.assertEqual(self._workspace_state(), old_state)
        recovered = FamilyTreeService(self.root)
        self.assertEqual(
            [person["full_name"] for person in recovered.get_tree_snapshot()["persons"]],
            [person["full_name"] for person in old_state[0]],
        )
        self.assertEqual(self._workspace_state(), old_state)
        self.assertFalse(list(self.root.glob(".workspace-txn-*")))

    def test_crash_after_no_install_manifest_update_keeps_old_workspace(self) -> None:
        old_state = self._workspace_state()
        staged = Path(self.tmp.name) / "no-install-crash"
        incoming = FamilyTreeService(staged)
        incoming.create_person({"full_name": "Új, crash előtti fa"})
        finalize_workspace(staged)
        repo_root = Path(__file__).resolve().parents[2]
        script = """
import os
import sys
from pathlib import Path
import backend.workspace as workspace
root, prepared = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve()
write_json = workspace._write_json_durable
write_transaction = workspace._write_transaction_journal
def fail_root_journal(path, value):
    if path.resolve() == (root / ".workspace-journal.json").resolve():
        raise OSError("root journal write failed")
    write_json(path, value)
def crash_after_no_install(transaction, journal):
    write_transaction(transaction, journal)
    if journal.get("rollback_complete"):
        os._exit(79)
workspace._write_json_durable = fail_root_journal
workspace._write_transaction_journal = crash_after_no_install
workspace.replace_workspace(root, prepared)
"""
        crashed = _run_crash_subprocess(
            [sys.executable, "-c", script, str(self.root), str(staged)],
            cwd=repo_root,
        )
        self.assertEqual(crashed.returncode, 79)
        manifest_path = next(self.root.glob(".workspace-txn-*/journal.json"))
        self.assertTrue(json.loads(manifest_path.read_text(encoding="utf-8"))["rollback_complete"])
        self.assertEqual(self._workspace_state(), old_state)
        recovered = FamilyTreeService(self.root)
        self.assertEqual(
            [person["full_name"] for person in recovered.get_tree_snapshot()["persons"]],
            [person["full_name"] for person in old_state[0]],
        )
        self.assertEqual(self._workspace_state(), old_state)
        self.assertFalse(list(self.root.glob(".workspace-txn-*")))

    def test_cleanup_fsync_failure_keeps_manifest_and_undo_state_consistent(self) -> None:
        before_undo = self.service.get_tree_snapshot()["undo"]["steps_available"]
        original_fsync = workspace_ops._fsync_directory
        failed = False

        def fail_after_journal_unlink(path: Path) -> None:
            nonlocal failed
            if (
                path.resolve() == self.root.resolve()
                and not (self.root / ".workspace-journal.json").exists()
                and not failed
            ):
                failed = True
                raise OSError("injected journal directory fsync failure")
            original_fsync(path)

        with mock.patch.object(workspace_ops, "_fsync_directory", side_effect=fail_after_journal_unlink):
            with self.assertRaises(WorkspaceSwapError) as ctx:
                self.service.import_gedcom(self._valid_gedcom())
        self.assertTrue(ctx.exception.committed)
        self.assertEqual(len(self.service._undo_stack), before_undo + 1)
        transactions = list(self.root.glob(".workspace-txn-*"))
        self.assertEqual(len(transactions), 1)
        self.assertTrue((transactions[0] / "old" / "family.db").is_file())
        self.assertTrue((transactions[0] / "journal.json").is_file())

        snapshot = self.service.get_tree_snapshot()
        self.assertEqual(snapshot["persons"][0]["full_name"], "Új Személy")
        self.assertFalse(list(self.root.glob(".workspace-txn-*")))
        undone = self.service.undo_last_action()
        self.assertEqual(undone["tree"]["persons"][0]["full_name"], "Régi családfa")

    def test_recovery_manifest_survives_process_crash_after_journal_unlink(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        root = Path(self.tmp.name) / "crash-cleanup"
        old = FamilyTreeService(root)
        old.create_person({"full_name": "Régi cleanup"})
        staged = Path(self.tmp.name) / "cleanup-new"
        incoming = FamilyTreeService(staged)
        incoming.create_person({"full_name": "Új cleanup"})
        finalize_workspace(staged)
        script = """
import os
import sys
from pathlib import Path
import backend.workspace as workspace
root, prepared = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve()
fsync = workspace._fsync_directory
def crash_after_unlink(path):
    if path.resolve() == root and not (root / ".workspace-journal.json").exists():
        os._exit(79)
    fsync(path)
workspace._fsync_directory = crash_after_unlink
workspace.replace_workspace(root, prepared)
"""
        crashed = _run_crash_subprocess(
            [sys.executable, "-c", script, str(root), str(staged)],
            cwd=repo_root,
        )
        self.assertEqual(crashed.returncode, 79)
        self.assertFalse((root / ".workspace-journal.json").exists())
        self.assertTrue(list(root.glob(".workspace-txn-*/journal.json")))

        recovered = FamilyTreeService(root)
        self.assertEqual(
            [person["full_name"] for person in recovered.get_tree_snapshot()["persons"]],
            ["Új cleanup"],
        )
        self.assertFalse(list(root.glob(".workspace-txn-*")))

    def test_journal_unlink_failure_keeps_backup_until_recovery(self) -> None:
        staged = Path(self.tmp.name) / "unlink-failure-new"
        incoming = FamilyTreeService(staged)
        incoming.create_person({"full_name": "Új unlink-failure"})
        finalize_workspace(staged)
        original_unlink = Path.unlink
        journal_path = (self.root / ".workspace-journal.json").resolve()

        def fail_journal_unlink(path: Path, *args, **kwargs) -> None:
            if path.resolve() == journal_path:
                raise PermissionError("injected journal unlink failure")
            original_unlink(path, *args, **kwargs)

        with mock.patch.object(Path, "unlink", fail_journal_unlink):
            with self.assertRaises(WorkspaceSwapError) as ctx:
                workspace_ops.replace_workspace(self.root, staged)
        self.assertTrue(ctx.exception.committed)
        self.assertTrue(journal_path.is_file())
        transactions = list(self.root.glob(".workspace-txn-*"))
        self.assertEqual(len(transactions), 1)
        self.assertTrue((transactions[0] / "old" / "family.db").is_file())

        recovered = FamilyTreeService(self.root)
        self.assertEqual(
            [person["full_name"] for person in recovered.get_tree_snapshot()["persons"]],
            ["Új unlink-failure"],
        )
        self.assertFalse(list(self.root.glob(".workspace-txn-*")))

    def test_cleanup_backup_deletion_failure_recovers_committed_generation(self) -> None:
        staged = Path(self.tmp.name) / "backup-delete-new"
        incoming = FamilyTreeService(staged)
        incoming.create_person({"full_name": "Új backup-delete"})
        finalize_workspace(staged)
        original_rmtree = workspace_ops.shutil.rmtree
        failed = False

        def fail_during_transaction_delete(path: Path, *args, **kwargs) -> None:
            nonlocal failed
            if path.name.startswith(".workspace-txn-") and not failed:
                failed = True
                backup_db = path / "old" / "family.db"
                backup_db.unlink()
                raise OSError("injected partial backup deletion")
            original_rmtree(path, *args, **kwargs)

        with mock.patch.object(workspace_ops.shutil, "rmtree", side_effect=fail_during_transaction_delete):
            with self.assertRaises(WorkspaceSwapError) as ctx:
                workspace_ops.replace_workspace(self.root, staged)
        self.assertTrue(ctx.exception.committed)
        transactions = list(self.root.glob(".workspace-txn-*"))
        self.assertEqual(len(transactions), 1)
        self.assertTrue((transactions[0] / "journal.json").is_file())

        recovered = FamilyTreeService(self.root)
        self.assertEqual(
            [person["full_name"] for person in recovered.get_tree_snapshot()["persons"]],
            ["Új backup-delete"],
        )
        self.assertFalse(list(self.root.glob(".workspace-txn-*")))

    def test_final_cleanup_fsync_failure_keeps_committed_generation(self) -> None:
        staged = Path(self.tmp.name) / "final-fsync-new"
        incoming = FamilyTreeService(staged)
        incoming.create_person({"full_name": "Új final-fsync"})
        finalize_workspace(staged)
        original_fsync = workspace_ops._fsync_directory
        root_fsync_after_removal = 0

        def fail_last_sync(path: Path) -> None:
            nonlocal root_fsync_after_removal
            if (
                path.resolve() == self.root.resolve()
                and not (self.root / ".workspace-journal.json").exists()
                and not list(self.root.glob(".workspace-txn-*"))
            ):
                root_fsync_after_removal += 1
                raise OSError("injected final transaction-directory fsync failure")
            original_fsync(path)

        with mock.patch.object(workspace_ops, "_fsync_directory", side_effect=fail_last_sync):
            with self.assertRaises(WorkspaceSwapError) as ctx:
                workspace_ops.replace_workspace(self.root, staged)
        self.assertTrue(ctx.exception.committed)
        self.assertEqual(root_fsync_after_removal, 1)
        self.assertFalse((self.root / ".workspace-journal.json").exists())
        self.assertFalse(list(self.root.glob(".workspace-txn-*")))

        recovered = FamilyTreeService(self.root)
        self.assertEqual(
            [person["full_name"] for person in recovered.get_tree_snapshot()["persons"]],
            ["Új final-fsync"],
        )

    def test_ftree_invalid_database_and_foreign_keys_are_rejected(self) -> None:
        source = FamilyTreeService(Path(self.tmp.name) / "invalid-source")
        existing = source.create_person({"full_name": "Érvényes sor"})
        invalid_conn = sqlite3.connect(source.db_path)
        try:
            invalid_conn.execute(
                """
                INSERT INTO parent_child (child_id, parent_id, relation_type, created_at)
                VALUES ('missing-child', ?, 'biological', '2026-01-01T00:00:00Z');
                """,
                (existing["id"],),
            )
            invalid_conn.commit()
        finally:
            invalid_conn.close()
        fk_archive = Path(self.tmp.name) / "foreign-key.ftree"
        source.export_package(fk_archive)

        before = self._workspace_state()
        with self.assertRaises(PackageError) as fk_error:
            self.service.import_package(fk_archive)
        self.assertEqual(fk_error.exception.code, "CORRUPT_DATABASE")
        self.assertEqual(self._workspace_state(), before)

        valid_source = FamilyTreeService(Path(self.tmp.name) / "corrupt-source")
        valid_source.create_person({"full_name": "Másik fa"})
        valid_archive = Path(self.tmp.name) / "valid.ftree"
        valid_source.export_package(valid_archive)
        corrupt_archive = Path(self.tmp.name) / "corrupt-database.ftree"
        corrupt_db = b"not a SQLite database"
        with zipfile.ZipFile(valid_archive) as source_zip, zipfile.ZipFile(
            corrupt_archive, "w"
        ) as target_zip:
            for entry in source_zip.infolist():
                data = source_zip.read(entry.filename)
                if entry.filename == "family.db":
                    data = corrupt_db
                elif entry.filename == "meta.json":
                    metadata = json.loads(data.decode("utf-8"))
                    metadata["checksums"]["family.db"] = hashlib.sha256(corrupt_db).hexdigest()
                    data = json.dumps(metadata, ensure_ascii=False).encode("utf-8")
                target_zip.writestr(entry.filename, data)
        with self.assertRaises(PackageError) as db_error:
            self.service.import_package(corrupt_archive)
        self.assertEqual(db_error.exception.code, "INVALID_DATABASE")
        self.assertEqual(self._workspace_state(), before)

        # A database claiming schema v5 but missing the new table must be
        # rejected before replace_workspace can touch the active generation.
        malformed_db = Path(self.tmp.name) / "missing-v5-table.db"
        with zipfile.ZipFile(valid_archive) as source_zip:
            malformed_db.write_bytes(source_zip.read("family.db"))
        malformed_conn = sqlite3.connect(malformed_db)
        try:
            self.assertEqual(malformed_conn.execute("PRAGMA user_version;").fetchone()[0], 5)
            malformed_conn.execute("DROP TABLE unknown_parent_slots;")
            malformed_conn.commit()
        finally:
            malformed_conn.close()
        malformed_bytes = malformed_db.read_bytes()
        malformed_archive = Path(self.tmp.name) / "missing-v5-table.ftree"
        with zipfile.ZipFile(valid_archive) as source_zip, zipfile.ZipFile(malformed_archive, "w") as target_zip:
            for entry in source_zip.infolist():
                data = source_zip.read(entry.filename)
                if entry.filename == "family.db":
                    data = malformed_bytes
                elif entry.filename == "meta.json":
                    metadata = json.loads(data.decode("utf-8"))
                    metadata["checksums"]["family.db"] = hashlib.sha256(malformed_bytes).hexdigest()
                    data = json.dumps(metadata, ensure_ascii=False).encode("utf-8")
                target_zip.writestr(entry.filename, data)
        with self.assertRaises(PackageError) as schema_error:
            self.service.import_package(malformed_archive)
        self.assertEqual(schema_error.exception.code, "INVALID_DATABASE_SCHEMA")
        self.assertEqual(self._workspace_state(), before)

    def test_metadata_staging_and_failed_rollback_are_reported(self) -> None:
        archive = Path(self.tmp.name) / "metadata-failure.ftree"
        self._package_with_person("Új generáció", archive)
        original_state = self._workspace_state()

        with mock.patch(
            "backend.package.write_workspace_meta", side_effect=OSError("metadata staging failed")
        ):
            with self.assertRaises(OSError):
                self.service.import_package(archive)
        self.assertEqual(self._workspace_state(), original_state)

        install = workspace_ops._install_path

        def fail_after_database_install(source: Path, destination: Path, previous: Path) -> None:
            install(source, destination, previous)
            if destination.name == "family.db":
                raise OSError("database install failed")

        with mock.patch.object(
            workspace_ops, "_install_path", side_effect=fail_after_database_install
        ), mock.patch.object(
            workspace_ops, "_restore_old_workspace", side_effect=OSError("rollback failed")
        ):
            with self.assertRaises(WorkspaceRecoveryError):
                self.service.import_package(archive)
        self.assertTrue((self.root / ".workspace-journal.json").is_file())

        self.assertEqual(self._workspace_state(), original_state)
        self.assertFalse((self.root / ".workspace-journal.json").exists())

    def test_sample_and_new_tree_failures_leave_previous_workspace_intact(self) -> None:
        original_state = self._workspace_state()
        with mock.patch("backend.service.initialize_workspace", side_effect=OSError("init failed")):
            with self.assertRaises(OSError):
                self.service.create_new_tree("Nem aktiválható")
        self.assertEqual(self._workspace_state(), original_state)

        create_person = FamilyRepository.create_person
        calls = 0

        def fail_second_person(repo: FamilyRepository, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("second sample person failed")
            return create_person(repo, **kwargs)

        with mock.patch.object(FamilyRepository, "create_person", fail_second_person):
            with self.assertRaises(OSError):
                self.service.seed_sample_family()
        self.assertEqual(self._workspace_state(), original_state)

        with mock.patch(
            "backend.service.finalize_workspace",
            side_effect=OSError("sample media/final validation failed"),
        ):
            with self.assertRaises(OSError):
                self.service.seed_sample_family()
        self.assertEqual(self._workspace_state(), original_state)

    def test_successful_replacements_write_fresh_checksums_and_undo_metadata(self) -> None:
        result = self.service.import_gedcom(self._valid_gedcom())
        self.assertEqual(result["imported"]["person_count"], 1)
        self._assert_checksums_match(self.service)

        undone = self.service.undo_last_action()
        self.assertEqual(undone["tree"]["persons"][0]["full_name"], "Régi családfa")
        self.assertEqual((self.root / self.avatar).read_bytes(), self.avatar_bytes)
        self._assert_checksums_match(self.service)

        self.service.create_new_tree("Üres családfa")
        self._assert_checksums_match(self.service)
        seeded = self.service.seed_sample_family()
        self.assertEqual(seeded["meta"]["person_count"], 7)
        self._assert_checksums_match(self.service)

        archive = Path(self.tmp.name) / "replacement.ftree"
        self._package_with_person("Csomag generáció", archive)
        imported = self.service.import_package(archive)
        self.assertEqual(imported["meta"]["person_count"], 1)
        self._assert_checksums_match(self.service)

    def test_process_crash_recovery_at_swap_boundaries(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        script = """
import os
import sys
from pathlib import Path
import backend.workspace as workspace

root, prepared, crash_at = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
install = workspace._install_path
def crash_after_install(source, destination, previous):
    install(source, destination, previous)
    if destination.name == crash_at:
        os._exit(73)
workspace._install_path = crash_after_install
workspace.replace_workspace(root, prepared)
"""
        for crash_at in ("media", "family.db", "meta.json"):
            with self.subTest(crash_at=crash_at):
                root = Path(self.tmp.name) / f"crash-{crash_at}"
                old = FamilyTreeService(root)
                old_person = old.create_person({"full_name": f"Régi {crash_at}"})
                old.upload_person_avatar(old_person["id"], TINY_PNG)
                expected = self._workspace_state(old)
                staged = Path(self.tmp.name) / f"prepared-{crash_at}"
                incoming = FamilyTreeService(staged)
                incoming.create_person({"full_name": f"Új {crash_at}"})
                finalize_workspace(staged)

                crashed = _run_crash_subprocess(
                    [sys.executable, "-c", script, str(root), str(staged), crash_at],
                    cwd=repo_root,
                )
                self.assertEqual(crashed.returncode, 73)

                recovered = FamilyTreeService(root)
                persons = recovered.get_tree_snapshot()["persons"]
                self.assertEqual([person["full_name"] for person in persons], [f"Régi {crash_at}"])
                avatar = persons[0]["avatar_path"]
                self.assertTrue((root / avatar).is_file())
                self.assertEqual(self._workspace_state(recovered)[:5], expected[:5])
                self.assertFalse((root / ".workspace-journal.json").exists())
                self.assertFalse(any(path.name.startswith(".workspace-txn-") for path in root.iterdir()))

    def test_process_crash_after_commit_keeps_complete_new_generation(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        root = Path(self.tmp.name) / "crash-committed"
        old = FamilyTreeService(root)
        old.create_person({"full_name": "Régi generáció"})
        staged = Path(self.tmp.name) / "prepared-committed"
        incoming = FamilyTreeService(staged)
        incoming.create_person({"full_name": "Új generáció"})
        finalize_workspace(staged)
        script = """
import os
import sys
from pathlib import Path
import backend.workspace as workspace

root, prepared = Path(sys.argv[1]), Path(sys.argv[2])
write_journal = workspace._write_json_durable
def crash_after_commit(path, value):
    write_journal(path, value)
    if path.name == ".workspace-journal.json" and value.get("phase") == "committed":
        os._exit(74)
workspace._write_json_durable = crash_after_commit
workspace.replace_workspace(root, prepared)
"""
        crashed = _run_crash_subprocess(
            [sys.executable, "-c", script, str(root), str(staged)],
            cwd=repo_root,
        )
        self.assertEqual(crashed.returncode, 74)

        recovered = FamilyTreeService(root)
        self.assertEqual(
            [person["full_name"] for person in recovered.get_tree_snapshot()["persons"]],
            ["Új generáció"],
        )
        self.assertFalse((root / ".workspace-journal.json").exists())
        self.assertFalse(any(path.name.startswith(".workspace-txn-") for path in root.iterdir()))
        self._assert_checksums_match(recovered)


class FastAPIMediaTests(unittest.TestCase):
    def test_media_stream_is_bounded_and_keeps_http_validators(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir) / "workspace"
            service = FamilyTreeService(root)
            media = root / "media" / "large.bin"
            payload = bytes(range(256)) * 1024
            media.write_bytes(payload)

            with mock.patch.dict(
                os.environ, {"FTREE_DATA_DIR": str(Path(tmp_dir) / "module-workspace")}
            ):
                from backend import fastapi_app
            from starlette.requests import Request

            def request(headers: dict[str, str] | None = None) -> Request:
                scope = {
                    "type": "http",
                    "asgi": {"version": "3.0"},
                    "http_version": "1.1",
                    "method": "GET",
                    "scheme": "http",
                    "path": "/media/large.bin",
                    "raw_path": b"/media/large.bin",
                    "query_string": b"",
                    "headers": [
                        (key.lower().encode("ascii"), value.encode("ascii"))
                        for key, value in (headers or {}).items()
                    ],
                    "client": ("127.0.0.1", 1),
                    "server": ("127.0.0.1", 8000),
                }
                return Request(scope)

            with mock.patch.object(fastapi_app, "service", service):
                response = asyncio.run(fastapi_app.serve_media("large.bin", request()))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["content-length"], str(len(payload)))
                etag = response.headers["etag"]
                last_modified = response.headers["last-modified"]

                acquired = threading.Event()

                def acquire_workspace() -> None:
                    with workspace_ops.workspace_operation(root):
                        acquired.set()

                lock_probe = threading.Thread(target=acquire_workspace)
                lock_probe.start()
                self.assertTrue(acquired.wait(timeout=2))
                lock_probe.join(timeout=2)
                self.assertFalse(lock_probe.is_alive())

                async def collect_chunks(iterator) -> list[bytes]:
                    return [chunk async for chunk in iterator]

                chunks = asyncio.run(collect_chunks(response.body_iterator))
                self.assertEqual(b"".join(chunks), payload)
                self.assertLessEqual(max(map(len, chunks)), 64 * 1024)

                not_modified = asyncio.run(
                    fastapi_app.serve_media(
                        "large.bin",
                        request({"If-None-Match": etag}),
                    )
                )
                self.assertEqual(not_modified.status_code, 304)
                self.assertEqual(not_modified.body, b"")
                self.assertEqual(not_modified.headers["etag"], etag)

                since_response = asyncio.run(
                    fastapi_app.serve_media(
                        "large.bin",
                        request({"If-Modified-Since": last_modified}),
                    )
                )
                self.assertEqual(since_response.status_code, 304)

                interrupted = asyncio.run(fastapi_app.serve_media("large.bin", request()))

                async def cancel_after_one_chunk(iterator) -> bytes:
                    first_chunk = await iterator.__anext__()
                    await iterator.aclose()
                    return first_chunk

                first_chunk = asyncio.run(cancel_after_one_chunk(interrupted.body_iterator))
                self.assertEqual(first_chunk, payload[: 64 * 1024])

            with workspace_ops.workspace_operation(root):
                self.assertTrue(media.is_file())

    def test_waiting_for_workspace_lock_does_not_block_event_loop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir) / "workspace"
            service = FamilyTreeService(root)
            (root / "media" / "photo.bin").write_bytes(b"photo")
            with mock.patch.dict(
                os.environ, {"FTREE_DATA_DIR": str(Path(tmp_dir) / "module-workspace")}
            ):
                from backend import fastapi_app
            from starlette.requests import Request

            request = Request(
                {
                    "type": "http",
                    "asgi": {"version": "3.0"},
                    "http_version": "1.1",
                    "method": "GET",
                    "scheme": "http",
                    "path": "/media/photo.bin",
                    "raw_path": b"/media/photo.bin",
                    "query_string": b"",
                    "headers": [],
                    "client": ("127.0.0.1", 1),
                    "server": ("127.0.0.1", 8000),
                }
            )
            entered = threading.Event()
            release = threading.Event()

            def hold_workspace() -> None:
                with workspace_ops.workspace_operation(root):
                    entered.set()
                    release.wait(timeout=3)

            holder = threading.Thread(target=hold_workspace)
            holder.start()
            self.assertTrue(entered.wait(timeout=2))

            async def request_while_locked() -> bool:
                task = asyncio.create_task(fastapi_app.serve_media("photo.bin", request))
                await asyncio.sleep(0.05)
                was_waiting = not task.done()
                release.set()
                response = await asyncio.wait_for(task, timeout=2)
                async for _ in response.body_iterator:
                    pass
                return was_waiting

            try:
                with mock.patch.object(fastapi_app, "service", service):
                    self.assertTrue(asyncio.run(request_while_locked()))
            finally:
                release.set()
                holder.join(timeout=2)
            self.assertFalse(holder.is_alive())

class BackblazeB2Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name) / "ws"
        self.service = FamilyTreeService(self.workspace)
        self.keyring = fake_keyring_module()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _configure(self) -> None:
        self.service.save_b2_settings(
            {
                "enabled": True,
                "bucket_name": "family-backup",
                "prefix": "family/tree",
                "key_id": "test-key-id",
                "application_key": "test-application-secret",
            }
        )

    def test_keyring_delete_failure_keeps_configuration(self) -> None:
        with mock.patch.dict(sys.modules, {"keyring": self.keyring}):
            self._configure()
            self.keyring.delete_password = lambda *_args: (_ for _ in ()).throw(
                self.keyring.errors.PasswordDeleteError("unlock cancelled")
            )
            with self.assertRaises(ValidationError) as error:
                self.service.disconnect_b2()
            self.assertEqual(error.exception.code, "B2_KEYRING_DELETE_FAILED")
            self.assertTrue((self.workspace / "cloud-storage.json").is_file())

    def test_application_key_is_only_saved_to_keyring(self) -> None:
        with mock.patch.dict(sys.modules, {"keyring": self.keyring}):
            settings = self.service.save_b2_settings(
                {
                    "enabled": False,
                    "bucket_name": "family-backup",
                    "prefix": "family/tree",
                    "key_id": "test-key-id",
                    "application_key": "test-application-secret",
                }
            )
            config_text = (self.workspace / "cloud-storage.json").read_text(encoding="utf-8")

            self.assertTrue(settings["application_key_set"])
            self.assertNotIn("test-application-secret", config_text)
            self.assertNotIn("test-application-secret", json.dumps(settings))
            self.service.disconnect_b2()
            self.assertEqual(self.keyring.secrets, {})
            self.assertFalse((self.workspace / "cloud-storage.json").exists())

    def test_secret_rotation_uses_separate_slots_and_removes_old_secret(self) -> None:
        with mock.patch.dict(sys.modules, {"keyring": self.keyring}):
            first = self.service.save_b2_settings({
                "enabled": False, "bucket_name": "family-backup", "prefix": "family/tree",
                "key_id": "old-key-id", "application_key": "old-secret",
            })
            old_config = json.loads((self.workspace / "cloud-storage.json").read_text(encoding="utf-8"))
            old_ref = old_config["secret_ref"]
            second = self.service.save_b2_settings({
                "enabled": False, "bucket_name": "family-backup", "prefix": "family/tree",
                "key_id": "new-key-id", "application_key": "new-secret",
            })
            new_config = json.loads((self.workspace / "cloud-storage.json").read_text(encoding="utf-8"))
            self.assertNotEqual(old_ref, new_config["secret_ref"])
            self.assertEqual(second["key_id"], "new-key-id")
            self.assertEqual(len(self.keyring.secrets), 1)
            self.assertEqual(
                self.keyring.get_password("Csaladfa-Backblaze-B2", self.service.b2_storage._keyring_username(new_config["secret_ref"])),
                "new-secret",
            )
            self.service.disconnect_b2()
            self.assertEqual(self.keyring.secrets, {})

    def test_interrupted_initial_secret_write_is_cleaned_from_pending_journal(self) -> None:
        storage = self.service.b2_storage
        with mock.patch.dict(sys.modules, {"keyring": self.keyring}):
            storage._write_pending_secret_rotation({"new_secret_ref": "orphan-ref", "old_secret_ref": None})
            storage._set_secret("orphan-ref", "orphan-secret")
            storage.get_settings()
            self.assertEqual(self.keyring.secrets, {})
            self.assertFalse(storage.pending_secret_path.exists())

    def test_application_key_is_not_saved_without_a_secure_keyring(self) -> None:
        with mock.patch.dict(sys.modules, {"keyring": None}):
            with self.assertRaises(ValidationError) as ctx:
                self.service.save_b2_settings(
                    {
                        "enabled": False,
                        "key_id": "test-key-id",
                        "application_key": "test-application-secret",
                    }
                )
        self.assertEqual(ctx.exception.code, "B2_KEYRING_UNAVAILABLE")
        self.assertFalse((self.workspace / "cloud-storage.json").exists())

    def test_b2_connection_probe_uses_configured_prefix(self) -> None:
        client = BackblazeB2Client(
            key_id="test-key-id", application_key="test-key", bucket_name="family-backup"
        )
        client._authorize = mock.Mock()
        client.bucket_id = "bucket-id"
        client._post_json = mock.Mock(return_value={})
        client.test_connection("private/family")
        client._post_json.assert_called_once_with(
            "b2_list_file_names",
            {"bucketId": "bucket-id", "prefix": "private/family/", "maxFileCount": 1},
        )

    def test_b2_connection_requires_all_access_modes(self) -> None:
        client = BackblazeB2Client(
            key_id="test-key-id",
            application_key="test-key",
            bucket_name="family-backup",
        )
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = json.dumps(
            {
                "authorizationToken": "token",
                "apiInfo": {"storageApi": {
                    "apiUrl": "https://api.example.test",
                    "downloadUrl": "https://download.example.test",
                    "bucketId": "bucket-id",
                    "bucketName": "family-backup",
                    "capabilities": ["listFiles", "readFiles"],
                }},
            }
        ).encode("utf-8")
        with mock.patch("backend.cloud_storage.urlopen", return_value=response):
            with self.assertRaises(ValidationError) as ctx:
                client.test_connection()
        self.assertEqual(ctx.exception.code, "B2_INSUFFICIENT_CAPABILITIES")

    def test_b2_connection_rejects_an_unscoped_or_mismatched_bucket(self) -> None:
        client = BackblazeB2Client(
            key_id="test-key-id",
            application_key="test-key",
            bucket_name="family-backup",
        )
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = json.dumps(
            {
                "authorizationToken": "token",
                "apiInfo": {"storageApi": {
                    "apiUrl": "https://api.example.test",
                    "downloadUrl": "https://download.example.test",
                    "bucketId": "other-bucket-id",
                    "bucketName": "other-bucket",
                    "capabilities": ["listFiles", "readFiles", "writeFiles"],
                }},
            }
        ).encode("utf-8")
        with mock.patch("backend.cloud_storage.urlopen", return_value=response):
            with self.assertRaises(ValidationError) as ctx:
                client.test_connection()
        self.assertEqual(ctx.exception.code, "B2_BUCKET_MISMATCH")

    def test_list_backups_paginates_and_omits_non_package_files(self) -> None:
        client = BackblazeB2Client(
            key_id="test-key-id",
            application_key="test-key",
            bucket_name="family-backup",
        )
        client._authorize = mock.Mock()
        client.bucket_id = "bucket-id"
        client._post_json = mock.Mock(
            side_effect=[
                {
                    "files": [
                        {
                            "fileId": "older-file-id",
                            "bucketId": "bucket-id",
                            "fileName": "family/tree/older.ftree",
                            "contentLength": 120,
                            "uploadTimestamp": 100,
                            "action": "upload",
                        },
                        {
                            "fileName": "family/tree/readme.txt",
                            "contentLength": 10,
                            "uploadTimestamp": 300,
                            "action": "upload",
                        },
                    ],
                    "nextFileName": "family/tree/newer.ftree",
                },
                {
                    "files": [
                        {
                            "fileId": "newer-file-id",
                            "bucketId": "bucket-id",
                            "fileName": "family/tree/newer.ftree",
                            "contentLength": 240,
                            "uploadTimestamp": 200,
                            "action": "upload",
                        }
                    ]
                },
            ]
        )

        backups = client.list_backups("family/tree")

        self.assertEqual([backup["file_name"] for backup in backups], [
            "family/tree/newer.ftree",
            "family/tree/older.ftree",
        ])
        self.assertEqual(client._post_json.call_count, 2)

    def test_b2_backup_can_be_restored_and_rejects_out_of_prefix_names(self) -> None:
        with mock.patch.dict(sys.modules, {"keyring": self.keyring}):
            self._configure()
            original = self.service.create_person({"full_name": "Eredeti Személy"})
            remote_files: dict[str, bytes] = {}

            def upload(file_name: str, archive_path: Path) -> dict[str, object]:
                remote_files[file_name] = archive_path.read_bytes()
                return {
                    "fileName": file_name,
                    "fileId": f"file-id-{len(remote_files)}",
                    "bucketId": "bucket-id",
                    "contentLength": len(remote_files[file_name]),
                    "uploadTimestamp": 1,
                }

            with mock.patch.object(BackblazeB2Client, "upload_file", side_effect=upload):
                backup_context = self.service.get_b2_settings()
                backup = self.service.create_b2_backup(backup_context)

            self.service.create_person({"full_name": "Új Személy"})

            def download(file_name: str, target_path: Path) -> None:
                target_path.write_bytes(remote_files[file_name])

            with mock.patch.object(BackblazeB2Client, "download_file_by_id", side_effect=lambda file_id, bucket_id, file_name, target: download(file_name, target)):
                with self.assertRaises(ValidationError):
                    self.service.restore_b2_backup("../outside.ftree", "file-id", "bucket-id")
                restored = self.service.restore_b2_backup(backup["file_name"], backup["file_id"], backup["bucket_id"])

            self.assertEqual(restored["tree"]["meta"]["person_count"], 1)
            self.assertEqual(restored["tree"]["persons"][0]["id"], original["id"])

            stale_context = self.service.get_b2_settings()
            self.service.create_person({"full_name": "Másik fülön módosítva"})
            with self.assertRaises(ConflictError) as stale_error:
                self.service.create_b2_backup(stale_context)
            self.assertEqual(stale_error.exception.code, "B2_WORKSPACE_CHANGED")

    def test_gedcom7_roundtrip_preserves_extensions_dates_and_legacy_ansi_import(self) -> None:
        gedcom7 = (
            "\ufeff0 HEAD\n"
            "1 SOUR InteropTest\n"
            "1 GEDC\n"
            "2 VERS 7.0.0\n"
            "1 SCHMA\n"
            "2 TAG _TREE https://example.test/tree-name\n"
            "0 @I1@ INDI\n"
            "1 NAME Jane /Doe/\n"
            "2 GIVN Jane\n"
            "2 SURN Doe\n"
            "1 SEX F\n"
            "1 FAMS @F1@\n"
            "2 NOTE spouse family link\n"
            "1 BIRT\n"
            "2 DATE ABT 12 FEB 1900\n"
            "2 PLAC Szeged, Hungary\n"
            "1 NOTE @@starts with at-sign\n"
            "2 CONT @@continued at-sign\n"
            "1 _OCC Historian\n"
            "0 @I2@ INDI\n"
            "1 NAME John /Doe/\n"
            "1 SEX M\n"
            "0 @I3@ INDI\n"
            "1 NAME Child /Doe/\n"
            "1 FAMC @F1@\n"
            "2 PEDI birth\n"
            "2 NOTE parent family link\n"
            "1 SOUR @S1@\n"
            "2 PAGE Registry book 4\n"
            "2 DATA Citation detail\n"
            "0 @F1@ FAM\n"
            "1 HUSB @I1@\n"
            "1 WIFE @I2@\n"
            "1 CHIL @I3@\n"
            "1 MARR Y\n"
            "2 DATE BET 1 JAN 1900 AND 31 DEC 1900\n"
            "2 PLAC Budapest, Hungary\n"
            "0 @S1@ SOUR\n"
            "1 TITL Birth register\n"
            "1 AUTH County archive\n"
            "1 DATA\n"
            "2 DATE 1901\n"
            "0 @R1@ REPO\n"
            "1 NAME Local archive\n"
            "0 TRLR\n"
        ).encode("utf-8")
        svc = FamilyTreeService(Path(self.tmp.name) / "ws_ged7")
        imported = svc.import_gedcom(gedcom7)

        by_name = {person["full_name"]: person for person in imported["tree"]["persons"]}
        self.assertIn("Jane Doe", by_name)
        jane = svc.get_person_bundle(by_name["Jane Doe"]["id"])
        self.assertEqual(jane["person"]["birth_date"], "~1900-02-12")
        child = svc.get_person_bundle(by_name["Child Doe"]["id"])
        self.assertEqual(len(child["sources"]), 1)

        exported = svc.export_gedcom()
        self.assertIn("2 DATE ABT 12 FEB 1900", exported)
        self.assertIn("2 DATE BET 1 JAN 1900 AND 31 DEC 1900", exported)
        self.assertIn("2 PLAC Szeged, Hungary", exported)
        self.assertIn("1 _OCC Historian", exported)
        self.assertIn("2 NOTE spouse family link", exported)
        self.assertIn("2 NOTE parent family link", exported)
        self.assertIn("1 NOTE @@starts with at-sign", exported)
        self.assertIn("2 CONT @@continued at-sign", exported)
        self.assertIn("0 @R1@ REPO", exported)
        self.assertIn("1 AUTH County archive", exported)
        self.assertIn("2 DATA Citation detail", exported)

        legacy_ansi = (
            "0 HEAD\n"
            "1 CHAR ANSI\n"
            "1 GEDC\n"
            "2 VERS 5.5.1\n"
            "0 @I1@ INDI\n"
            "1 NAME /Kovács/ Béla\n"
            "0 TRLR\n"
        ).encode("cp1250")
        ansi_service = FamilyTreeService(Path(self.tmp.name) / "ws_ansi")
        ansi_result = ansi_service.import_gedcom(legacy_ansi)
        self.assertEqual(ansi_result["tree"]["persons"][0]["full_name"], "Kovács Béla")

        invalid_v7_encoding = (
            "0 HEAD\n1 GEDC\n2 VERS 7.0.0\n"
            "0 @I1@ INDI\n1 NAME /Kovács/ Béla\n0 TRLR\n"
        ).encode("cp1250")
        with self.assertRaises(PackageError) as encoding_ctx:
            ansi_service.import_gedcom(invalid_v7_encoding)
        self.assertEqual(encoding_ctx.exception.code, "INVALID_GEDCOM_ENCODING")


class HTTPServerIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.service = FamilyTreeService(Path(self.tmp.name) / "ws")
        self.server = FamilyTreeHTTPServer(("127.0.0.1", 0), self.service)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tmp.cleanup()

    def _req(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request_headers = dict(headers or {})
        if body is not None:
            request_headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=data,
            headers=request_headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def _post_raw(self, path: str, raw_bytes: bytes, content_type: str = "application/octet-stream") -> tuple[int, dict]:
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=raw_bytes,
            headers={"Content-Type": content_type},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def test_unknown_parent_http_endpoints(self) -> None:
        child = self.service.create_person({"full_name": "HTTP ismeretlen szülő gyermeke"})
        parent = self.service.create_person({"full_name": "HTTP később ismert szülő"})

        status, created = self._req(
            "POST",
            "/api/unknown-parent-slots",
            {"child_id": child["id"], "relation_type": "biological", "expected_workspace_revision": self.service.get_tree_snapshot()["workspace_revision"]},
        )
        self.assertEqual(status, 201)
        slot_id = created["unknown_parent_slot"]["id"]

        status, resolved = self._req(
            "POST",
            f"/api/unknown-parent-slots/{slot_id}/resolve",
            {"parent_id": parent["id"], "expected_workspace_revision": self.service.get_tree_snapshot()["workspace_revision"]},
        )
        self.assertEqual(status, 200)
        self.assertEqual(resolved["relation"]["parent_id"], parent["id"])

        status, created_again = self._req(
            "POST",
            "/api/unknown-parent-slots",
            {"child_id": child["id"], "relation_type": "adoptive", "expected_workspace_revision": self.service.get_tree_snapshot()["workspace_revision"]},
        )
        self.assertEqual(status, 201)
        second_slot_id = created_again["unknown_parent_slot"]["id"]
        status, deleted = self._req(
            "DELETE", f"/api/unknown-parent-slots/{second_slot_id}", {"expected_workspace_revision": self.service.get_tree_snapshot()["workspace_revision"]}
        )
        self.assertEqual(status, 200)
        self.assertEqual(deleted["deleted"]["id"], second_slot_id)

    def test_media_socket_writes_do_not_hold_workspace_lock(self) -> None:
        (self.service.workspace_dir / "media" / "large.bin").write_bytes(b"x" * (128 * 1024))
        body_started = threading.Event()
        allow_write = threading.Event()
        workspace_acquired = threading.Event()
        handler_errors: list[BaseException] = []

        class BlockingWriter:
            def write(self, data: bytes) -> int:
                if len(data) == 64 * 1024 and not body_started.is_set():
                    body_started.set()
                    if not allow_write.wait(timeout=3):
                        raise TimeoutError("test socket writer was not released")
                return len(data)

            def flush(self) -> None:
                pass

            def close(self) -> None:
                pass

        writer = BlockingWriter()

        class FakeRequest:
            def makefile(self, mode: str, buffering: int | None = None):
                if "r" in mode:
                    return io.BytesIO(
                        b"GET /media/large.bin HTTP/1.1\r\n"
                        b"Host: localhost\r\nConnection: close\r\n\r\n"
                    )
                return writer

            def sendall(self, data: bytes) -> None:
                writer.write(data)

            def setsockopt(self, *args) -> None:
                pass

            def close(self) -> None:
                pass

        def serve_request() -> None:
            try:
                FamilyTreeRequestHandler(
                    FakeRequest(),
                    ("127.0.0.1", 12345),
                    SimpleNamespace(service=self.service, static_dir=None),
                )
            except BaseException as exc:
                handler_errors.append(exc)

        handler_thread = threading.Thread(target=serve_request)
        handler_thread.start()
        try:
            self.assertTrue(body_started.wait(timeout=2), msg=repr(handler_errors))

            def acquire_workspace() -> None:
                with workspace_ops.workspace_operation(self.service.workspace_dir):
                    workspace_acquired.set()

            lock_probe = threading.Thread(target=acquire_workspace)
            lock_probe.start()
            self.assertTrue(workspace_acquired.wait(timeout=2))
            lock_probe.join(timeout=2)
            self.assertFalse(lock_probe.is_alive())
        finally:
            allow_write.set()
            handler_thread.join(timeout=3)
        self.assertFalse(handler_thread.is_alive())
        self.assertEqual(handler_errors, [])

    def test_rest_api_flow_and_hungarian_errors(self) -> None:
        status, missing_media = self._req("GET", "/media/not-found.png")
        self.assertEqual(status, 404)
        self.assertEqual(missing_media["error"]["code"], "not_found")
        with workspace_ops.workspace_operation(self.service.workspace_dir):
            pass

        status, health = self._req("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["version"], BACKEND_VERSION)
        self.assertEqual(health["backend_version"], BACKEND_VERSION)

        status, b2_default = self._req(
            "GET", "/api/storage/b2", headers={"Origin": "http://127.0.0.1:3000"}
        )
        self.assertEqual(status, 200)
        self.assertFalse(b2_default["enabled"])
        status, same_origin_settings = self._req(
            "GET", "/api/storage/b2", headers={"Sec-Fetch-Site": "same-origin"}
        )
        self.assertEqual(status, 200)
        self.assertFalse(same_origin_settings["enabled"])
        status, cross_origin_settings = self._req(
            "GET", "/api/storage/b2", headers={"Origin": "https://example.com"}
        )
        self.assertEqual(status, 422)
        self.assertEqual(cross_origin_settings["error"]["code"], "B2_INVALID_ORIGIN")

        fake_keyring = fake_keyring_module()
        with mock.patch.dict(sys.modules, {"keyring": fake_keyring}):
            status, b2_saved = self._req(
                "PATCH",
                "/api/storage/b2",
                {
                    "enabled": False,
                    "bucket_name": "family-backup",
                    "prefix": "family/tree",
                    "key_id": "test-key-id",
                    "application_key": "do-not-return-this-secret",
                },
                headers={"Origin": "http://127.0.0.1:3000"},
            )
            self.assertEqual(status, 200)
            self.assertNotIn("do-not-return-this-secret", json.dumps(b2_saved))
            self.assertNotIn(
                "do-not-return-this-secret",
                (self.service.workspace_dir / "cloud-storage.json").read_text(encoding="utf-8"),
            )

            status, cross_origin = self._req(
                "DELETE",
                "/api/storage/b2",
                headers={"Origin": "https://example.com"},
            )
            self.assertEqual(status, 422)
            self.assertEqual(cross_origin["error"]["code"], "B2_INVALID_ORIGIN")

            status, b2_disconnected = self._req(
                "DELETE",
                "/api/storage/b2",
                headers={"Origin": "http://127.0.0.1:3000"},
            )
            self.assertEqual(status, 200)
            self.assertTrue(b2_disconnected["disconnected"])
            self.assertFalse((self.service.workspace_dir / "cloud-storage.json").exists())

        status, ver = self._req("GET", "/api/version")
        self.assertEqual(status, 200)
        self.assertEqual(ver["backend_version"], BACKEND_VERSION)
        self.assertEqual(ver["schema_version"], CURRENT_SCHEMA_VERSION)
        self.assertEqual(ver["api_contract_version"], 3)

        # 404 returns structured ok:false Hungarian error
        status, not_found = self._req("GET", "/api/ismeretlen-veg-pont")
        self.assertEqual(status, 404)
        self.assertIs(not_found["ok"], False)
        self.assertEqual(not_found["error"]["code"], "not_found")
        self.assertIn("nem található", not_found["error"]["message"])

        # Invalid chronological order via REST API returns 422 with structured Hungarian error
        status, bad_person = self._req(
            "POST",
            "/api/persons",
            {"full_name": "Hibás Dátum", "birth_date": "1990", "death_date": "1980"},
        )
        self.assertEqual(status, 422)
        self.assertIs(bad_person["ok"], False)
        self.assertEqual(bad_person["error"]["code"], "validation_error")
        self.assertIn("nem lehet korábbi", bad_person["error"]["message"])

        status, created = self._req(
            "POST",
            "/api/persons",
            {"full_name": "Minta János", "birth_date": "1955.", "gender": "male"},
        )
        self.assertEqual(status, 201)
        pid = created["person"]["id"]
        self.assertEqual(created["person"]["birth_date"], "1955")

        status, partner_res = self._req(
            "POST",
            f"/api/persons/{pid}/quick-partner",
            {"full_name": "Minta Jánosné", "birth_name": "Kis Mária", "gender": "female", "start_date": "1979"},
        )
        self.assertEqual(status, 201)
        uid = partner_res["union"]["id"]

        status, child_res = self._req(
            "POST",
            f"/api/persons/{pid}/quick-child",
            {"full_name": "Minta Dóra", "gender": "female", "birth_date": "1982. 04.", "union_id": uid},
        )
        self.assertEqual(status, 201)
        self.assertEqual(child_res["person"]["birth_date"], "1982-04")
        self.assertEqual(len(child_res["relations"]), 2)

        # Export via HTTP, tamper, and verify CHECKSUM_MISMATCH structured JSON response
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/api/package/export") as dl_resp:
            exported_bytes = dl_resp.read()
        exported_file = Path(self.tmp.name) / "http_export.ftree"
        exported_file.write_bytes(exported_bytes)
        tampered_http = Path(self.tmp.name) / "http_tampered.ftree"
        with zipfile.ZipFile(exported_file, "r") as zin, zipfile.ZipFile(tampered_http, "w") as zout:
            for item in zin.infolist():
                payload = zin.read(item.filename)
                if item.filename == "family.db":
                    payload = b"corrupted" + payload[9:]
                zout.writestr(item.filename, payload)

        status, import_err = self._post_raw("/api/package/import", tampered_http.read_bytes())
        self.assertEqual(status, 400)
        self.assertIs(import_err["ok"], False)
        self.assertEqual(import_err["error"]["code"], "CHECKSUM_MISMATCH")
        self.assertIn("SHA-256", import_err["error"]["message"])
        self.assertTrue(import_err["error"].get("hint"))

        status, snap = self._req("GET", "/api/tree")
        self.assertEqual(status, 200)
        self.assertEqual(snap["meta"]["person_count"], 3)
        self.assertEqual(snap["meta"]["union_count"], 1)
        self.assertEqual(snap["meta"]["relation_count"], 2)
        self.assertTrue(snap["undo"]["can_undo"])
        self.assertEqual(snap["undo"]["steps_available"], 3)

        status, undo_res = self._req("POST", "/api/undo", {})
        self.assertEqual(status, 200)
        self.assertEqual(undo_res["tree"]["meta"]["person_count"], 2)
        self.assertIn("Visszavonva:", undo_res["message"])

        # Sources REST API endpoints
        status, add_src = self._req(
            "POST",
            f"/api/persons/{pid}/sources",
            {
                "source_type": "document",
                "title": "Katonai igazolvány",
                "reference": "1974 / Budapest",
                "citation_note": "3. oldal",
            },
        )
        self.assertEqual(status, 201)
        sid = add_src["source"]["id"]
        self.assertEqual(len(add_src["sources"]), 1)

        status, list_src = self._req("GET", "/api/sources")
        self.assertEqual(status, 200)
        self.assertEqual(len(list_src["sources"]), 1)

        # GEDCOM export & import via HTTP
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/api/gedcom/export") as ged_resp:
            self.assertEqual(ged_resp.status, 200)
            ged_bytes = ged_resp.read()
        ged_text = ged_bytes.decode("utf-8")
        self.assertIn("Katonai igazolvány", ged_text)
        self.assertIn("/Minta/ János", ged_text)

        status, ged_bad = self._post_raw("/api/gedcom/import", b"")
        self.assertEqual(status, 400)
        self.assertEqual(ged_bad["error"]["code"], "EMPTY_GEDCOM")

        status, ged_ok = self._post_raw("/api/gedcom/import", ged_bytes, content_type="text/plain")
        self.assertEqual(status, 200)
        self.assertEqual(ged_ok["imported"]["person_count"], 2)
        self.assertEqual(ged_ok["imported"]["source_count"], 1)
        self.assertEqual(ged_ok["tree"]["persons"][0]["full_name"], "Minta János")

        # Unlink source via DELETE on newly imported tree person
        imp_pid = ged_ok["tree"]["persons"][0]["id"]
        imp_bundle_status, imp_bundle = self._req("GET", f"/api/persons/{imp_pid}")
        self.assertEqual(imp_bundle_status, 200)
        imp_sid = imp_bundle["sources"][0]["source_id"]
        del_status, del_res = self._req("DELETE", f"/api/persons/{imp_pid}/sources/{imp_sid}")
        self.assertEqual(del_status, 200)
        self.assertEqual(del_res["sources"], [])

    def test_media_download_stream_returns_exact_file_content(self) -> None:
        person = self.service.create_person({"full_name": "Média teszt"})
        media_path = self.service.upload_person_avatar(person["id"], TINY_PNG)["person"][
            "avatar_path"
        ]
        with urllib.request.urlopen(
            f"http://127.0.0.1:{self.port}/{media_path}"
        ) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.read(), (self.service.workspace_dir / media_path).read_bytes())

    def test_static_spa_serving_and_traversal_protection(self) -> None:
        static_root = Path(self.tmp.name) / "static_dist"
        assets_dir = static_root / "assets"
        assets_dir.mkdir(parents=True)
        (static_root / "index.html").write_text("<html><body>Csaladfa SPA</body></html>", encoding="utf-8")
        (assets_dir / "app.js").write_text("console.log('ok');", encoding="utf-8")

        spa_server = FamilyTreeHTTPServer(("127.0.0.1", 0), self.service, static_dir=static_root)
        spa_port = spa_server.server_address[1]
        spa_thread = threading.Thread(target=spa_server.serve_forever, daemon=True)
        spa_thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{spa_port}/") as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn("Csaladfa SPA", resp.read().decode("utf-8"))

            with urllib.request.urlopen(f"http://127.0.0.1:{spa_port}/assets/app.js") as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn("console.log('ok')", resp.read().decode("utf-8"))

            with self.assertRaises(urllib.error.HTTPError) as err_ctx:
                urllib.request.urlopen(f"http://127.0.0.1:{spa_port}/../ws/family.db")
            self.assertEqual(err_ctx.exception.code, 404)
            err_ctx.exception.close()

            with self.assertRaises(urllib.error.HTTPError) as api_err_ctx:
                urllib.request.urlopen(f"http://127.0.0.1:{spa_port}/api/nem-letezo")
            self.assertEqual(api_err_ctx.exception.code, 404)
            api_err_ctx.exception.close()
        finally:
            spa_server.shutdown()
            spa_server.server_close()
            spa_thread.join(timeout=2)


class VersionScriptTests(unittest.TestCase):
    def test_semver_bump_and_path_detection(self) -> None:
        from scripts.bump_version import (
            bump_semver,
            detect_targets_from_paths,
            read_backend_version,
            read_frontend_version,
            write_backend_version,
            write_frontend_version,
        )

        self.assertEqual(bump_semver("0.1.0", "patch"), "0.1.1")
        self.assertEqual(bump_semver("0.1.5", "minor"), "0.2.0")
        self.assertEqual(bump_semver("1.4.9", "major"), "2.0.0")

        self.assertEqual(detect_targets_from_paths(["backend/server.py"]), (True, False))
        self.assertEqual(detect_targets_from_paths(["src/App.tsx"]), (False, True))
        self.assertEqual(detect_targets_from_paths(["backend/models.py", "src/components/Footer.tsx"]), (True, True))
        self.assertEqual(detect_targets_from_paths(["README.md", "backend/version.py"]), (False, False))

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            be_file = tmp_path / "version.py"
            be_file.write_text('BACKEND_VERSION = "0.1.0"\n__version__ = BACKEND_VERSION\n', encoding="utf-8")
            fe_file = tmp_path / "package.json"
            fe_file.write_text('{\n  "name": "test",\n  "version": "0.1.0"\n}\n', encoding="utf-8")

            self.assertEqual(read_backend_version(be_file), "0.1.0")
            self.assertEqual(read_frontend_version(fe_file), "0.1.0")
            write_backend_version("0.1.1", be_file)
            write_frontend_version("0.2.0", fe_file)
            self.assertEqual(read_backend_version(be_file), "0.1.1")
            self.assertEqual(read_frontend_version(fe_file), "0.2.0")


if __name__ == "__main__":
    unittest.main()
