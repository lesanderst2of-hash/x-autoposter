"""Actual package integrity, omitted files and unsafe input, without runtime state."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import file_manifest as manifest

ROOT = Path(__file__).resolve().parents[1]


class FileManifestTests(unittest.TestCase):
    def test_actual_repository_manifest_matches_complete_tracked_package(self):
        names = manifest.tracked_names(ROOT) if (ROOT / ".git").exists() else None
        count = manifest.check_manifest(ROOT, names=names)
        self.assertGreater(count, 0)

    def package(self, root):
        names = ["xautoposter/example.py", "docs/example.md"]
        for name in names:
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("Synthetic release file\n", encoding="utf-8")
        data = manifest.build_manifest(root, names)
        (root / manifest.MANIFEST).write_text(json.dumps(data), encoding="utf-8")
        return names, data

    def test_tracked_file_omission_fails_even_when_every_recorded_hash_matches(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            names, data = self.package(root)
            data["files"].pop()
            (root / manifest.MANIFEST).write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(ValueError):
                manifest.check_manifest(root, names=names)

    def test_changed_payload_fails_and_archive_check_needs_no_git(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            names, _ = self.package(root)
            with patch.object(manifest, "tracked_names", side_effect=AssertionError("Git access")):
                self.assertEqual(manifest.check_manifest(root), 2)
            (root / names[0]).write_text("Changed payload", encoding="utf-8")
            with self.assertRaises(ValueError):
                manifest.check_manifest(root)

    def test_forbidden_or_duplicate_tracked_paths_fail_before_reading_any_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for names in (["safe.py", ".env"], ["reports/state.db"], ["../outside"],
                          [".venv/bin/python"], ["safe.py", "safe.py"]):
                with self.subTest(names=names), patch.object(
                        Path, "read_bytes", side_effect=AssertionError("payload read")):
                    with self.assertRaises(ValueError):
                        manifest.build_manifest(root, names)

    def test_six_hundred_payload_files_are_verified_and_larger_lists_fail_before_reads(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "docs").mkdir()
            names = [f"docs/fixture-{index}.md" for index in range(600)]
            for name in names:
                (root / name).write_text("Synthetic release file\n", encoding="utf-8")
            data = manifest.build_manifest(root, names + [manifest.MANIFEST])
            self.assertEqual(len(data["files"]), 600)
            (root / manifest.MANIFEST).write_text(json.dumps(data), encoding="utf-8")
            self.assertEqual(manifest.check_manifest(root, names=names), 600)
            (root / names[-1]).write_text("Changed boundary payload", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "differs"):
                manifest.check_manifest(root, names=names)
            for invalid in ([], names + ["docs/one-too-many.md"]):
                with self.subTest(count=len(invalid)), patch.object(
                        Path, "read_bytes", side_effect=AssertionError("payload read")):
                    with self.assertRaisesRegex(ValueError, "Invalid or duplicate"):
                        manifest.build_manifest(root, invalid)

    def test_default_cli_checks_without_rewriting_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.package(root)
            before = (root / manifest.MANIFEST).read_bytes()
            with (patch.object(manifest, "ROOT", root),
                  patch.object(manifest, "write_bytes", side_effect=AssertionError("write"))):
                self.assertEqual(manifest.main([]), 0)
            self.assertEqual((root / manifest.MANIFEST).read_bytes(), before)

    def test_combined_release_uses_only_trusted_exact_retirement_list(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            names, _ = self.package(root)
            retired = "xautoposter/retired_fixture.py"
            with patch.object(manifest.updater, "RETIRED_COMMENT_FILES", frozenset({retired}), create=True):
                data = manifest.build_manifest(root, names)
                self.assertEqual(data["removed_files"], [retired])
                (root / manifest.MANIFEST).write_text(json.dumps(data), encoding="utf-8")
                self.assertEqual(manifest.check_manifest(root, names=names), 2)
                for changes in ({"removed_files": []}, {"removed_files": [".env"]}):
                    (root / manifest.MANIFEST).write_text(json.dumps({**data, **changes}), encoding="utf-8")
                    with self.assertRaises(ValueError):
                        manifest.check_manifest(root, names=names)
                (root / retired).write_text("Retired payload still present", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "still in the package"):
                    manifest.build_manifest(root, names)
                with self.assertRaisesRegex(ValueError, "still tracked"):
                    manifest.build_manifest(root, names + [retired])


if __name__ == "__main__":
    unittest.main()
