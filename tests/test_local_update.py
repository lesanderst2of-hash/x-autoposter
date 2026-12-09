"""Offline updater preserves secrets, ledgers, existing virtualenv and rollback."""

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from xautoposter.config import load
from xautoposter.security import local_file_lock

SPEC = importlib.util.spec_from_file_location("local_update_fixture", Path(__file__).resolve().parents[1] / "scripts/update_local.py")
updater = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(updater)


class UpdateTests(unittest.TestCase):
    def test_old_incoming_fifteen_cannot_override_current_ten_or_budget(self):
        current, incoming = load(), load()
        current["schedule"]["daily_target"] = 10
        incoming["schedule"]["daily_target"] = 15
        preserved, _ = updater.migrated_config(current, incoming)
        self.assertEqual(preserved["schedule"], current["schedule"])
        self.assertEqual(preserved["ai"], current["ai"])
        self.assertEqual(preserved["buffer"], current["buffer"])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.source = Path(self.temp.name).resolve() / "new"
        self.target = Path(self.temp.name).resolve() / "old"
        self.files = {"config/settings.json": json.dumps(load()), "xautoposter/cli.py": "# new code\n", "pyproject.toml": "# new metadata\n"}
        for root in (self.source, self.target):
            for name, data in self.files.items():
                p = root / name
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes((data if root == self.source or name == "config/settings.json" else "# old version\n").encode("utf-8"))
        self.manifest = {"version": "1.6.3", "credentials_included": False, "files": [{"path": name, "bytes": len(data.encode()), "sha256": hashlib.sha256(data.encode()).hexdigest()} for name, data in self.files.items()]}
        self.write_manifest()
        self.original = {name: (self.target / name).read_bytes() for name in self.files}

    def write_manifest(self):
        p = self.source / "docs/FILE_MANIFEST.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(self.manifest), encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def test_upgrade_never_reads_secrets_and_preserves_all_runtime_data(self):
        protected = {".env": b"unissued fixture credential", "reports/ai-cost-tests.db": b"ledger fixture", ".venv/keep": b"venv fixture"}
        for name, data in protected.items():
            p = self.target / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
        read = Path.read_bytes
        def protected_read(path):
            if path == self.target / ".env" or "reports" in path.parts or ".venv" in path.parts:
                self.fail("Updater read private runtime state")
            return read(path)
        with patch.object(Path, "read_bytes", protected_read), patch("socket.getaddrinfo", side_effect=AssertionError("network")):
            result = updater.update(self.source, self.target)
        self.assertEqual(result["status"], "updated")
        self.assertEqual(result["api_calls"], 0)
        self.assertFalse(result["credentials_read"])
        for name, data in protected.items():
            self.assertEqual((self.target / name).read_bytes(), data)
        for name in self.files:
            self.assertEqual((Path(result["backup_folder"]) / name).read_bytes(), self.original[name])

    def test_tampering_is_rejected_before_any_writes(self):
        (self.source / "xautoposter/cli.py").write_text("tampered")
        with self.assertRaises(ValueError):
            updater.update(self.source, self.target)
        for name, data in self.original.items():
            self.assertEqual((self.target / name).read_bytes(), data)
        self.assertFalse((self.target / "upgrade-backups").exists())

    def test_six_hundred_payload_files_update_with_manifest_and_hashes(self):
        for index in range(600 - len(self.manifest["files"])):
            name = f"docs/fixture-{index}.md"
            data = f"Synthetic release payload {index}\n".encode()
            (self.source / name).write_bytes(data)
            self.manifest["files"].append({"path": name, "bytes": len(data),
                                            "sha256": hashlib.sha256(data).hexdigest()})
        self.write_manifest()
        # This is a package-count/hash boundary test. Keep every real file write,
        # replacement and backup, but count durability requests instead of making
        # 601 repeated physical flushes on a hosted Windows disk. The small-package
        # tests and atomic-writer test below still exercise the real fsync syscall.
        with patch.object(updater.os, "fsync") as synced:
            result = updater.update(self.source, self.target)
        self.assertEqual(synced.call_count, 601)
        self.assertEqual(result["files_updated"], 601)
        for row in self.manifest["files"]:
            data = (self.target / row["path"]).read_bytes()
            # Operator configuration may be normalized by the established updater.
            if row["path"] != "config/settings.json":
                self.assertEqual(len(data), row["bytes"])
                self.assertEqual(hashlib.sha256(data).hexdigest(), row["sha256"])
        self.assertEqual((self.target / "docs/FILE_MANIFEST.json").read_bytes(),
                         (self.source / "docs/FILE_MANIFEST.json").read_bytes())

    def test_atomic_writer_flushes_before_replace_and_preserves_old_file_on_failure(self):
        path = self.target / "xautoposter/cli.py"
        original = path.read_bytes()
        payload = b"# synthetic atomic update\n"
        real_sync, real_replace = updater.os.fsync, updater.os.replace
        for failure in (None, "sync", "replace"):
            with self.subTest(failure=failure):
                path.write_bytes(original)
                events = []

                def sync(fd):
                    # Buffered bytes must already have reached the OS before the
                    # durability request, and the destination is still unchanged.
                    self.assertEqual(os.fstat(fd).st_size, len(payload))
                    self.assertEqual(path.read_bytes(), original)
                    events.append("sync")
                    if failure == "sync":
                        raise OSError("synthetic fsync failure")
                    real_sync(fd)

                def replace(source, destination):
                    self.assertEqual(events, ["sync"])
                    self.assertEqual(path.read_bytes(), original)
                    events.append("replace")
                    if failure == "replace":
                        raise OSError("synthetic replace failure")
                    real_replace(source, destination)

                with (patch.object(updater.os, "fsync", side_effect=sync),
                      patch.object(updater.os, "replace", side_effect=replace)):
                    if failure:
                        with self.assertRaisesRegex(OSError, "synthetic"):
                            updater.write_bytes(path, payload, 0o600)
                    else:
                        updater.write_bytes(path, payload, 0o600)
                self.assertEqual(path.read_bytes(), original if failure else payload)
                self.assertEqual(events, ["sync"] if failure == "sync" else ["sync", "replace"])
                self.assertEqual(list(path.parent.glob(".upgrade-*")), [])

    def test_empty_and_six_hundred_one_file_packages_fail_before_payload_reads_or_writes(self):
        read = Path.read_bytes
        def manifest_only(path):
            if path != self.source / "docs/FILE_MANIFEST.json":
                self.fail("Oversized update read a payload before checking its bound")
            return read(path)
        for count in (0, 601):
            with self.subTest(count=count):
                self.manifest["files"] = [{"path": f"docs/fixture-{index}.md"}
                                          for index in range(count)]
                self.write_manifest()
                with patch.object(Path, "read_bytes", manifest_only):
                    with self.assertRaisesRegex(ValueError, "Invalid update size"):
                        updater.update(self.source, self.target)
                self.assertFalse((self.target / "upgrade-backups").exists())
                for name, data in self.original.items():
                    self.assertEqual((self.target / name).read_bytes(), data)

    def test_traversal_credential_ledger_and_symlink_destinations_are_rejected(self):
        for name in ("../outside", "/absolute", ".env", ".env.local", "reports/a.json", ".venv/python", "data.sqlite3"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                updater.safe_path(self.target, name)
        (self.target / "xautoposter/cli.py").unlink()
        (self.target / "xautoposter/cli.py").symlink_to(self.source / "xautoposter/cli.py")
        with self.assertRaises(ValueError):
            updater.update(self.source, self.target)

    def test_write_failure_restores_original_files(self):
        original_write = updater.write_bytes
        calls = 0
        def once(path, data, mode):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("fixture write failure")
            return original_write(path, data, mode)
        with patch.object(updater, "write_bytes", once), self.assertRaises(OSError):
            updater.update(self.source, self.target)
        for name, data in self.original.items():
            self.assertEqual((self.target / name).read_bytes(), data)
        self.assertFalse((self.target / "docs/FILE_MANIFEST.json").exists())

    def retired_files(self, names):
        originals = {}
        for name in names:
            path = self.target / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(("retired fixture: " + name).encode())
            path.chmod(0o755)
            originals[name] = path.read_bytes()
        self.manifest["removed_files"] = list(names)
        self.write_manifest()
        return originals

    def test_comment_files_are_removed_under_lock_with_recoverable_backups(self):
        originals = self.retired_files(sorted(updater.RETIRED_COMMENT_FILES))
        protected = {".env": b"fixture credential", "reports/discovery-assistant.html": b"history",
                     "reports/discovery.db": b"comment ledger",
                     "cloud-console/analytics-console.mjs": b"shared analytics",
                     "xautoposter/x_cli_tracking.py": b"shared reader"}
        for name, data in protected.items():
            path = self.target / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        unlink = Path.unlink
        read = Path.read_bytes

        def guarded_unlink(path, *args, **kwargs):
            if path in [self.target / name for name in originals]:
                with local_file_lock(str(self.target / "config/settings.json") + ".console.lock") as acquired:
                    self.assertFalse(acquired, "Removal must use the existing configuration lock")
            return unlink(path, *args, **kwargs)

        def guarded_read(path):
            if path in [self.target / name for name in protected]:
                self.fail("Updater read a shared or historical file unrelated to the update")
            return read(path)

        with patch.object(Path, "unlink", guarded_unlink), patch.object(Path, "read_bytes", guarded_read):
            result = updater.update(self.source, self.target)
        self.assertEqual(result["files_removed"], len(originals))
        self.assertFalse(result["ledgers_changed"])
        for name, data in originals.items():
            self.assertFalse((self.target / name).exists())
            self.assertEqual((Path(result["backup_folder"]) / name).read_bytes(), data)
        for name, data in protected.items():
            self.assertEqual((self.target / name).read_bytes(), data)

    def test_unapproved_duplicate_and_incoming_removal_paths_abort_before_writes(self):
        retired = "xautoposter/discovery_cloud.py"
        for removed in (["reports/discovery-assistant.html"], [".env"], ["../outside"],
                        ["xautoposter/analytics_cli.py"], [retired, retired], [None], "not-a-list"):
            with self.subTest(removed=removed):
                self.manifest["removed_files"] = removed
                self.write_manifest()
                with self.assertRaises(ValueError):
                    updater.update(self.source, self.target)
                self.assertFalse((self.target / "upgrade-backups").exists())
                self.assertEqual((self.target / "xautoposter/cli.py").read_bytes(),
                                 self.original["xautoposter/cli.py"])
        self.manifest["removed_files"] = [retired]
        self.write_manifest()
        (self.source / retired).write_text("still included")
        with self.assertRaisesRegex(ValueError, "still in update source"):
            updater.update(self.source, self.target)

    def test_symlinked_comment_file_or_parent_cannot_be_removed(self):
        name = "xautoposter/discovery_cloud.py"
        path = self.target / name
        path.symlink_to(self.source / "xautoposter/cli.py")
        self.manifest["removed_files"] = [name]
        self.write_manifest()
        with self.assertRaisesRegex(ValueError, "Symlink"):
            updater.update(self.source, self.target)
        self.assertTrue(path.is_symlink())
        path.unlink()
        (self.target / "cloud-console").symlink_to(self.source, target_is_directory=True)
        self.manifest["removed_files"] = ["cloud-console/assets/discovery.js"]
        self.write_manifest()
        with self.assertRaisesRegex(ValueError, "Symlink"):
            updater.update(self.source, self.target)
        self.assertFalse((self.target / "upgrade-backups").exists())

    def test_removal_failure_rolls_back_deleted_files_modes_and_new_code(self):
        names = ["xautoposter/discovery_ai.py", "deploy/comment_candidates.py"]
        originals = self.retired_files(names)
        original_modes = {name: (self.target / name).stat().st_mode & 0o777 for name in names}
        if os.name == "posix":
            self.assertEqual(set(original_modes.values()), {0o755})
        unlink = Path.unlink
        failed = False

        def fail_second(path, *args, **kwargs):
            nonlocal failed
            if path == self.target / names[1] and not failed:
                failed = True
                self.assertFalse((self.target / names[0]).exists())
                raise OSError("fixture removal failure")
            return unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", fail_second), self.assertRaisesRegex(OSError, "removal failure"):
            updater.update(self.source, self.target)
        self.assertTrue(failed)
        for name, data in originals.items():
            self.assertEqual((self.target / name).read_bytes(), data)
            self.assertEqual((self.target / name).stat().st_mode & 0o777, original_modes[name])
        for name, data in self.original.items():
            self.assertEqual((self.target / name).read_bytes(), data)
        self.assertFalse((self.target / "docs/FILE_MANIFEST.json").exists())

    def test_already_absent_retired_files_are_safe_and_reported_as_zero(self):
        self.manifest["removed_files"] = ["xautoposter/discovery_cloud.py"]
        self.write_manifest()
        result = updater.update(self.source, self.target)
        self.assertEqual(result["status"], "updated")
        self.assertEqual(result["files_removed"], 0)

    def test_configuration_lock_blocks_update(self):
        with local_file_lock(str(self.target / "config/settings.json") + ".console.lock") as acquired:
            self.assertTrue(acquired)
            with self.assertRaises(ValueError):
                updater.update(self.source, self.target)
        self.assertEqual((self.target / "config/settings.json").read_bytes(), self.original["config/settings.json"])

    def test_same_folder_is_noop(self):
        result = updater.update(self.source, self.source)
        self.assertEqual(result["status"], "already_in_new_folder")
        self.assertEqual(result["api_calls"], 0)

    def test_current_operator_preferences_budget_and_source_flags_are_preserved(self):
        old = load()
        old["editorial"]["blocked_terms"] = ["用户额外排除词"]
        old["editorial"]["persona"] = "用户自定义的观察口吻"
        old["schedule"]["daily_target"] = 12
        old["ai"]["monthly_budget_usd"] = 3.0
        old["collection"]["max_age_hours"] = 18
        src = next(s for s in old["sources"] if s["id"] == "microsoft-cn")
        src.update(url=updater.OLD_MICROSOFT_RSS, allowed_domains=["news.microsoft.com"], enabled=False, trust=0.8)
        (self.target / "config/settings.json").write_text(json.dumps(old))
        with patch("socket.getaddrinfo", side_effect=AssertionError("network")):
            result = updater.update(self.source, self.target)
        cfg = load(self.target / "config/settings.json")
        self.assertEqual(cfg["editorial"], old["editorial"])
        self.assertEqual(cfg["schedule"], old["schedule"])
        self.assertEqual(cfg["ai"], old["ai"])
        self.assertEqual(cfg["collection"], old["collection"])
        migrated = next(s for s in cfg["sources"] if s["id"] == "microsoft-cn")
        self.assertEqual(migrated["url"], "https://blogs.microsoft.com/feed/")
        self.assertFalse(migrated["enabled"])
        self.assertEqual(migrated["trust"], 0.8)
        self.assertEqual(result["configuration_mode"], "preserve_preferences_and_update_stock_rss")

    def test_custom_source_url_is_not_overwritten(self):
        old = load()
        next(s for s in old["sources"] if s["id"] == "microsoft-cn")["url"] = "https://blogs.microsoft.com/custom-feed/"
        (self.target / "config/settings.json").write_text(json.dumps(old))
        updater.update(self.source, self.target)
        self.assertEqual(load(self.target / "config/settings.json"), old)

    def test_legacy_configuration_receives_already_approved_editorial_setup(self):
        old = load()
        del old["editorial"]["content_policy"]
        old["editorial"]["topics"] = []
        (self.target / "config/settings.json").write_text(json.dumps(old))
        result = updater.update(self.source, self.target)
        self.assertEqual(load(self.target / "config/settings.json"), load(self.source / "config/settings.json"))
        self.assertEqual(result["configuration_mode"], "apply_editorial_setup")

    def test_invalid_target_configuration_aborts_without_writes_or_backup(self):
        (self.target / "config/settings.json").write_text("invalid fixture config")
        with self.assertRaises(ValueError):
            updater.update(self.source, self.target)
        self.assertEqual((self.target / "xautoposter/cli.py").read_bytes(), self.original["xautoposter/cli.py"])
        self.assertFalse((self.target / "upgrade-backups").exists())


class TargetResolutionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.home = self.root / "本机 home"
        self.legacy = self.home / "Desktop/x-autoposter"

    def project(self, root):
        for name in updater.PROJECT_MARKERS:
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("fixture marker", encoding="utf-8")
        return root

    def test_moved_installed_root_precedes_legacy_desktop(self):
        installed = self.project(self.home / "Desktop/X 计划/x-autoposter")
        self.project(self.legacy)
        self.assertEqual(updater.resolve_target(installed, home=self.home), installed)

    def test_adjacent_project_precedes_legacy_desktop(self):
        incoming = self.root / "X 计划/x-autoposter-v1.6.3"
        installed = self.project(incoming.parent / "x-autoposter")
        self.project(self.legacy)
        self.assertEqual(updater.resolve_target(incoming, home=self.home), installed)

    def test_legacy_desktop_remains_supported(self):
        self.project(self.legacy)
        incoming = self.root / "独立解压的新版本"
        self.assertEqual(updater.resolve_target(incoming, home=self.home), self.legacy)

    def test_explicit_target_has_priority_and_failure_never_falls_back(self):
        installed = self.project(self.root / "X 计划/x-autoposter")
        explicit = self.project(self.root / "指定的原项目")
        self.project(self.legacy)
        self.assertEqual(updater.resolve_target(installed, explicit, home=self.home), explicit)
        with self.assertRaises(ValueError):
            updater.resolve_target(installed, self.root / "missing", home=self.home)

    def test_other_project_locations_are_not_searched(self):
        self.project(self.home / "Documents/x-autoposter")
        self.project(self.root / "unrelated/x-autoposter")
        with self.assertRaises(ValueError):
            updater.resolve_target(self.root / "incoming", home=self.home)

    def test_incomplete_known_candidate_is_rejected_without_fallback(self):
        installed = self.root / "X 计划/x-autoposter"
        installed.mkdir(parents=True)
        self.project(self.legacy)
        with self.assertRaises(ValueError):
            updater.resolve_target(installed, home=self.home)

    def test_linked_root_parent_or_project_marker_is_rejected(self):
        installed = self.project(self.root / "actual/x-autoposter")
        linked = self.root / "linked"
        linked.symlink_to(installed.parent, target_is_directory=True)
        with self.assertRaises(ValueError):
            updater.resolve_target(self.root / "incoming", linked / "x-autoposter", home=self.home)
        linked_root = self.root / "x-autoposter"
        linked_root.symlink_to(installed, target_is_directory=True)
        with self.assertRaises(ValueError):
            updater.resolve_target(self.root / "incoming", home=self.home)
        marker = installed / "config/settings.json"
        marker.unlink()
        marker.symlink_to(installed / "pyproject.toml")
        with self.assertRaises(ValueError):
            updater.resolve_target(installed, home=self.home)

    def test_resolve_only_prints_path_without_reading_or_changing_project(self):
        installed = self.project(self.root / "中文 路径/x-autoposter")
        stdout, stderr = io.StringIO(), io.StringIO()
        with (patch.object(updater, "ROOT", installed),
              patch.object(updater, "update", side_effect=AssertionError("update")),
              patch.object(Path, "read_text", side_effect=AssertionError("file contents")),
              patch.object(Path, "read_bytes", side_effect=AssertionError("file contents")),
              patch("socket.getaddrinfo", side_effect=AssertionError("network")),
              contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr)):
            self.assertEqual(updater.main(["--resolve-target"]), 0)
        self.assertEqual(stdout.getvalue(), str(installed) + "\n")
        self.assertEqual(stderr.getvalue(), "")
        self.assertFalse((installed / "reports").exists())
        self.assertFalse((installed / "upgrade-backups").exists())

    def test_cli_explicit_target_is_used_by_update(self):
        installed = self.project(self.root / "X 计划/x-autoposter")
        explicit = self.project(self.root / "另一项目")
        with (patch.object(updater, "ROOT", installed),
              patch.object(updater, "update", return_value={"status": "already_in_new_folder"}) as update,
              contextlib.redirect_stdout(io.StringIO())):
            self.assertEqual(updater.main(["--target", str(explicit)]), 0)
        update.assert_called_once_with(installed, explicit)

    def test_resolve_failure_keeps_stdout_empty_and_update_unstarted(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with (patch.object(updater, "ROOT", self.root / "incoming"),
              patch.object(updater, "update", side_effect=AssertionError("update")),
              contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr)):
            self.assertEqual(updater.main(["--resolve-target", "--target", str(self.root / "missing")]), 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("--target", stderr.getvalue())
