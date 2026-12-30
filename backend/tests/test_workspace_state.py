from __future__ import annotations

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
from backend.models import WorkspaceRecoveryError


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


if __name__ == "__main__":
    unittest.main()
