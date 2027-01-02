from __future__ import annotations

import hashlib
import json
from pathlib import Path
import tempfile
import unittest
import zipfile

from backend.package import export_ftree_package, finalize_workspace, import_ftree_package_checked, initialize_workspace
from backend.workspace import replace_workspace
from backend.workspace_state import (
    TRASH_FILE,
    UNDO_FILE,
    ensure_workspace_state_files,
    read_state_file,
    write_state_file,
)
from backend.models import PackageError, ValidationError, WorkspaceRecoveryError
from backend.service import FamilyTreeService
import uuid


class WorkspaceStateFileTests(unittest.TestCase):
    def test_initialization_creates_separate_versioned_files_with_shared_workspace_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            ensure_workspace_state_files(root)

            trash = read_state_file(root, "trash")
            undo = read_state_file(root, "undo")

            self.assertEqual(trash["format"], "csaladfa-trash")
            self.assertEqual(undo["format"], "csaladfa-undo")
            self.assertEqual(trash["format_version"], 1)
            self.assertEqual(undo["format_version"], 1)
            self.assertEqual(trash["workspace_id"], undo["workspace_id"])
            self.assertTrue((root / TRASH_FILE).is_file())
            self.assertTrue((root / UNDO_FILE).is_file())

    def test_missing_sidecar_is_recreated_using_existing_workspace_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            ensure_workspace_state_files(root)
            original_id = read_state_file(root, "trash")["workspace_id"]
            (root / UNDO_FILE).unlink()

            ensure_workspace_state_files(root)

            self.assertEqual(read_state_file(root, "undo")["workspace_id"], original_id)

    def test_corrupt_or_mismatched_sidecar_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            ensure_workspace_state_files(root)
            (root / TRASH_FILE).write_text("{broken", encoding="utf-8")
            with self.assertRaises(WorkspaceRecoveryError):
                ensure_workspace_state_files(root)

    def test_trash_rejects_missing_or_mismatched_person_payload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            ensure_workspace_state_files(root)
            current = read_state_file(root, "trash")
            invalid = {
                **current,
                "revision": 1,
                "items": [{
                    "trash_item_id": "trash-1",
                    "person_id": "person-1",
                    "status": "deleted",
                }],
            }
            with self.assertRaises(WorkspaceRecoveryError):
                write_state_file(root, "trash", invalid, expected_revision=0)

            invalid["items"][0]["payload"] = {"person": {"id": "different-person"}}
            with self.assertRaises(WorkspaceRecoveryError):
                write_state_file(root, "trash", invalid, expected_revision=0)

            invalid["items"][0]["payload"]["person"]["id"] = "person-1"
            with self.assertRaises(WorkspaceRecoveryError):
                write_state_file(root, "trash", invalid, expected_revision=0)

    def test_trash_rejects_malformed_nested_rows_on_read_and_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            service = FamilyTreeService(root)
            person = service.create_person({"full_name": "Teszt személy"})
            service.delete_person(person["id"])
            current = read_state_file(root, "trash")
            for location, key, value in (
                ("payload", "unions_before", {}),
                ("payload", "relations", [None]),
                ("payload", "unknown_parent_slots", [{"id": "slot-1"}]),
                ("payload", "person_sources", [{"source_id": "source-1"}]),
                ("payload", "gedcom_metadata", [{"entity_id": "person-1"}]),
                ("item", "unions_after", [{}]),
                ("item", "relations_after", [{"child_id": "child-1"}]),
                ("item", "unknown_parent_slots_after", [1]),
            ):
                with self.subTest(key=key):
                    invalid = json.loads(json.dumps(current))
                    invalid["revision"] += 1
                    item = invalid["items"][0]
                    target = item["payload"] if location == "payload" else item
                    target[key] = value
                    with self.assertRaises(WorkspaceRecoveryError):
                        write_state_file(root, "trash", invalid, expected_revision=current["revision"])
                    (root / TRASH_FILE).write_text(json.dumps(invalid), encoding="utf-8")
                    with self.assertRaises(WorkspaceRecoveryError):
                        read_state_file(root, "trash")
                    (root / TRASH_FILE).write_text(json.dumps(current), encoding="utf-8")

    def test_revision_compare_and_swap_and_unique_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            ensure_workspace_state_files(root)
            current = read_state_file(root, "undo")
            updated = dict(current)
            updated["revision"] = 1
            updated["operations"] = [{"operation_id": "op-1", "operation_type": "test"}]
            write_state_file(root, "undo", updated, expected_revision=0)

            self.assertEqual(read_state_file(root, "undo")["revision"], 1)
            with self.assertRaises(WorkspaceRecoveryError):
                write_state_file(root, "undo", updated, expected_revision=0)

            duplicate = dict(updated)
            duplicate["revision"] = 2
            duplicate["operations"] = [
                {"operation_id": "same"},
                {"operation_id": "same"},
            ]
            with self.assertRaises(WorkspaceRecoveryError):
                write_state_file(root, "undo", duplicate, expected_revision=1)

    def test_undo_generation_is_backward_compatible_and_cannot_decrease(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            ensure_workspace_state_files(root)
            undo_path = root / UNDO_FILE
            legacy = read_state_file(root, "undo")
            legacy.pop("undo_generation")
            undo_path.write_text(json.dumps(legacy), encoding="utf-8")

            # Existing v1 sidecars without the new field are interpreted as
            # generation zero and are upgraded on their next atomic write.
            current = read_state_file(root, "undo")
            self.assertEqual(current["undo_generation"], 0)
            advanced = {
                **current,
                "revision": current["revision"] + 1,
                "undo_generation": 1,
            }
            write_state_file(root, "undo", advanced, expected_revision=current["revision"])
            self.assertEqual(read_state_file(root, "undo")["undo_generation"], 1)

            downgrade = {
                **advanced,
                "revision": advanced["revision"] + 1,
                "undo_generation": 0,
            }
            with self.assertRaisesRegex(WorkspaceRecoveryError, "nem csökkenthető"):
                write_state_file(root, "undo", downgrade, expected_revision=advanced["revision"])

    def test_new_undo_snapshots_remain_usable_after_generation_advance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            service = FamilyTreeService(root)
            self.assertEqual(service._advance_undo_generation(), 1)
            person = service.create_person({"full_name": "Generáció után felvett személy"})
            service.update_person(person["id"], {"full_name": "Módosított név"})

            service.undo_last_action()

            restored = next(
                row for row in service.get_tree_snapshot()["persons"]
                if row["id"] == person["id"]
            )
            self.assertEqual(restored["full_name"], "Generáció után felvett személy")
            self.assertEqual(read_state_file(root, "undo")["undo_generation"], 1)

    def test_workspace_swap_preserves_and_restores_both_sidecars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "active"
            staged = Path(tmp) / "staged"
            initialize_workspace(root)
            initialize_workspace(staged)

            trash = read_state_file(staged, "trash")
            trash["revision"] = 1
            trash["items"] = [{"trash_item_id": "trash-1"}]
            write_state_file(staged, "trash", trash, expected_revision=0)
            undo = read_state_file(staged, "undo")
            undo["revision"] = 1
            undo["operations"] = [{"operation_id": "undo-1"}]
            write_state_file(staged, "undo", undo, expected_revision=0)
            finalize_workspace(staged)

            replace_workspace(root, staged)
            self.assertEqual(read_state_file(root, "trash")["items"], [{"trash_item_id": "trash-1"}])
            self.assertEqual(read_state_file(root, "undo")["operations"], [{"operation_id": "undo-1"}])

    def test_ftree_round_trip_contains_and_restores_sidecars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "source"
            restored = Path(tmp) / "restored"
            archive = Path(tmp) / "tree.ftree"
            initialize_workspace(root)

            trash = read_state_file(root, "trash")
            trash["revision"] = 1
            trash["items"] = [{"trash_item_id": "trash-roundtrip"}]
            write_state_file(root, "trash", trash, expected_revision=0)
            undo = read_state_file(root, "undo")
            undo["revision"] = 1
            undo["operations"] = [{"operation_id": "undo-roundtrip"}]
            write_state_file(root, "undo", undo, expected_revision=0)
            finalize_workspace(root)

            export_ftree_package(root, archive)
            with zipfile.ZipFile(archive) as package:
                self.assertIn(TRASH_FILE, package.namelist())
                self.assertIn(UNDO_FILE, package.namelist())

            initialize_workspace(restored)
            import_ftree_package_checked(archive, restored)
            self.assertEqual(read_state_file(restored, "trash")["items"], [{"trash_item_id": "trash-roundtrip"}])
            self.assertEqual(read_state_file(restored, "undo")["operations"], [{"operation_id": "undo-roundtrip"}])


    def test_dangling_sidecar_symlink_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            root.mkdir()
            try:
                (root / TRASH_FILE).symlink_to(root / "missing-target")
            except OSError:
                self.skipTest("Symlink creation is not available on this platform.")
            with self.assertRaises(WorkspaceRecoveryError):
                ensure_workspace_state_files(root)
            self.assertTrue((root / TRASH_FILE).is_symlink())

    def test_undo_snapshot_restores_both_sidecars_and_workspace_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            service = FamilyTreeService(root)
            before_trash = read_state_file(root, "trash")
            before_undo = read_state_file(root, "undo")
            snapshot = service._make_undo_snapshot("sidecar regression")
            service._commit_undo(snapshot)

            changed_trash = dict(before_trash)
            changed_trash["revision"] = 1
            changed_trash["items"] = [{"trash_item_id": "later-trash"}]
            write_state_file(root, "trash", changed_trash, expected_revision=0)
            changed_undo = dict(before_undo)
            changed_undo["revision"] = 1
            changed_undo["operations"] = [{"operation_id": "later-operation"}]
            write_state_file(root, "undo", changed_undo, expected_revision=0)

            service.undo_last_action()
            self.assertEqual(read_state_file(root, "trash"), before_trash)
            self.assertEqual(read_state_file(root, "undo"), before_undo)

    def test_workspace_verification_rejects_mismatched_sidecar_ids(self) -> None:
        from backend.workspace import _verify_workspace

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            initialize_workspace(root)
            undo = read_state_file(root, "undo")
            undo["workspace_id"] = str(uuid.uuid4())
            (root / UNDO_FILE).write_text(json.dumps(undo), encoding="utf-8")
            with self.assertRaisesRegex(WorkspaceRecoveryError, "másik workspace-hez tartozik"):
                _verify_workspace(root, check_checksums=False)

    def test_corrupt_backup_sidecar_is_rejected_before_live_workspace_changes(self) -> None:
        from backend.workspace import _restore_old_workspace

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            transaction = root / ".workspace-txn-00000000000000000000000000000000"
            old_dir = transaction / "old"
            initialize_workspace(root)
            initialize_workspace(old_dir)
            original_trash = (root / TRASH_FILE).read_bytes()
            (old_dir / TRASH_FILE).write_text("{broken", encoding="utf-8")
            journal = {
                "transaction_id": "00000000000000000000000000000000",
                "old_present": {
                    "family.db": True,
                    "meta.json": True,
                    "media": True,
                    TRASH_FILE: True,
                    UNDO_FILE: True,
                },
            }
            with self.assertRaises(WorkspaceRecoveryError):
                _restore_old_workspace(root, transaction, journal)
            self.assertEqual((root / TRASH_FILE).read_bytes(), original_trash)
            self.assertTrue((root / "family.db").is_file())

    def test_revision_compare_and_swap_serializes_concurrent_writers(self) -> None:
        import threading

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            ensure_workspace_state_files(root)
            barrier = threading.Barrier(2)
            outcomes: list[str] = []

            def update(operation_id: str) -> None:
                document = read_state_file(root, "undo")
                document["revision"] = 1
                document["operations"] = [{"operation_id": operation_id}]
                barrier.wait()
                try:
                    write_state_file(root, "undo", document, expected_revision=0)
                    outcomes.append("success")
                except WorkspaceRecoveryError:
                    outcomes.append("conflict")

            threads = [threading.Thread(target=update, args=(f"op-{i}",)) for i in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=5)
            self.assertEqual(sorted(outcomes), ["conflict", "success"])
            self.assertEqual(read_state_file(root, "undo")["revision"], 1)

    def test_recovery_journal_requires_legacy_presence_flags(self) -> None:
        from backend.workspace import _restore_old_workspace

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            transaction = root / ".workspace-txn-00000000000000000000000000000000"
            initialize_workspace(root)
            (transaction / "old").mkdir(parents=True)
            journal = {
                "transaction_id": "00000000000000000000000000000000",
                "old_present": {"family.db": True, "media": True},
            }
            with self.assertRaises(WorkspaceRecoveryError):
                _restore_old_workspace(root, transaction, journal)

    def test_import_rejects_present_sidecar_without_checksum(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "source"
            restored = Path(tmp) / "restored"
            archive = Path(tmp) / "tree.ftree"
            initialize_workspace(root)
            finalize_workspace(root)
            export_ftree_package(root, archive)

            rewritten = Path(tmp) / "rewritten.ftree"
            with zipfile.ZipFile(archive, "r") as source, zipfile.ZipFile(rewritten, "w") as target:
                for info in source.infolist():
                    payload = source.read(info.filename)
                    if info.filename == "meta.json":
                        metadata = json.loads(payload.decode("utf-8"))
                        metadata["checksums"].pop(TRASH_FILE, None)
                        payload = json.dumps(metadata, ensure_ascii=False).encode("utf-8")
                    target.writestr(info, payload)

            initialize_workspace(restored)
            with self.assertRaises(PackageError) as raised:
                import_ftree_package_checked(rewritten, restored)
            self.assertEqual(raised.exception.code, "CHECKSUM_MISMATCH")


    def test_invalid_tombstone_is_quarantined_without_blocking_other_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            service = FamilyTreeService(root)
            first = service.create_person({"full_name": "Első személy"})
            second = service.create_person({"full_name": "Második személy"})
            service.delete_person(first["id"])
            service.delete_person(second["id"])

            document = read_state_file(root, "trash")
            target = next(item for item in document["items"] if item["person_id"] == first["id"])
            target["payload"]["person"]["full_name"] = 42
            (root / TRASH_FILE).write_text(
                json.dumps(document, ensure_ascii=False), encoding="utf-8"
            )

            visible = service.list_trash()
            quarantined = service.list_quarantined_trash()

            self.assertEqual([item["person_id"] for item in visible], [second["id"]])
            self.assertEqual(len(quarantined), 1)
            self.assertEqual(quarantined[0]["person_id"], first["id"])
            self.assertIn("full_name", quarantined[0]["reason"])
            persisted = read_state_file(root, "trash")
            quarantined_entry = next(
                item for item in persisted["items"] if item["person_id"] == first["id"]
            )
            self.assertEqual(quarantined_entry["status"], "quarantined")
            self.assertEqual(quarantined_entry["quarantine_original_entry"]["payload"]["person"]["full_name"], 42)

    def test_workspace_replacement_advances_generation_and_invalidates_other_service_undo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            first_service = FamilyTreeService(root)
            second_service = FamilyTreeService(root)

            person = first_service.create_person({"full_name": "Régi személy"})
            generation_before = read_state_file(root, "undo")["undo_generation"]

            second_service.create_new_tree("Új családfa")

            generation_after = read_state_file(root, "undo")["undo_generation"]
            self.assertGreater(generation_after, generation_before)
            self.assertEqual(second_service.list_persons(), [])
            with self.assertRaisesRegex(ValidationError, "érvényét vesztette"):
                first_service.undo_last_action()
            self.assertEqual(first_service.list_persons(), [])

    def test_commit_undo_does_not_read_sidecar_after_mutation_commit(self) -> None:
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            service = FamilyTreeService(root)
            snapshot = service._make_undo_snapshot("post-commit publication")

            with patch(
                "backend.service.read_state_file",
                side_effect=OSError("transient sidecar read failure"),
            ):
                service._commit_undo(snapshot)

            self.assertEqual(len(service._undo_stack), 1)
            self.assertEqual(service._undo_stack[-1].label, "post-commit publication")



    def test_write_state_file_accepts_large_monotonic_generation_in_one_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            ensure_workspace_state_files(root)
            current = read_state_file(root, "undo")
            updated = {
                **current,
                "revision": current["revision"] + 1,
                "undo_generation": 10**12,
            }
            write_state_file(root, "undo", updated, expected_revision=current["revision"])
            self.assertEqual(read_state_file(root, "undo")["undo_generation"], 10**12)

    def test_workspace_swap_into_fresh_destination_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / "fresh"
            staged = Path(tmp) / "staged"
            initialize_workspace(staged)
            finalize_workspace(staged)

            installed_metadata = replace_workspace(destination, staged)

            self.assertTrue((destination / "family.db").is_file())
            self.assertEqual(read_state_file(destination, "undo")["undo_generation"], 1)
            self.assertEqual(
                installed_metadata["checksums"][UNDO_FILE],
                hashlib.sha256((destination / UNDO_FILE).read_bytes()).hexdigest(),
            )

    def test_ordinary_undo_preserves_remaining_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = FamilyTreeService(Path(tmp) / "workspace")
            person = service.create_person({"full_name": "Első állapot"})
            service.update_person(person["id"], {"full_name": "Második állapot"})

            service.undo_last_action()

            snapshot = service.get_tree_snapshot()
            self.assertEqual(snapshot["undo"]["steps_available"], 1)
            self.assertEqual(snapshot["persons"][0]["full_name"], "Első állapot")

            service.undo_last_action()
            self.assertEqual(service.get_tree_snapshot()["persons"], [])

    def test_workspace_replacement_preserving_generation_never_lowers_barrier(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "active"
            staged = Path(tmp) / "staged"
            service = FamilyTreeService(root)
            service._advance_undo_generation()
            initialize_workspace(staged)
            finalize_workspace(staged)

            replace_workspace(root, staged, preserve_undo_generation=True)

            self.assertEqual(read_state_file(root, "undo")["undo_generation"], 1)

if __name__ == "__main__":
    unittest.main()
