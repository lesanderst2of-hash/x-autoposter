"""Real-package offline upgrade rehearsal, using temporary operator data only."""

import copy
import importlib.util
import json
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from xautoposter.config import load
from xautoposter.database import Database
from xautoposter.scheduling import daily_quiet_window
from xautoposter.util import digest, iso


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("package_update_fixture", ROOT / "scripts/update_local.py")
updater = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(updater)
NOW = datetime(2026, 10, 22, 5, tzinfo=timezone.utc)


class RealPackageUpdateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.source = self.root / "新版完整包"
        self.target = self.root / "原有项目"
        self.manifest_data = (ROOT / "docs/FILE_MANIFEST.json").read_bytes()
        self.manifest = json.loads(self.manifest_data)
        # Copy the real release payload, not a self-made three-file manifest.
        # No ignored runtime files, credentials or installed dependencies enter it.
        for row in self.manifest["files"]:
            source = updater.safe_path(ROOT, row["path"])
            destination = updater.safe_path(self.source, row["path"])
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(source.read_bytes())
        (self.source / "docs/FILE_MANIFEST.json").write_bytes(self.manifest_data)
        self.target.mkdir()
        self.original_code = b"# Synthetic old installed code; never imported.\n"
        for name in ("pyproject.toml", "xautoposter/cli.py", "xautoposter/ai.py"):
            path = self.target / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(self.original_code)
        self.operator_config = copy.deepcopy(load())
        self.operator_config["editorial"]["persona"] = "保留的操作者自定义表达"
        self.operator_config["sources"][0]["enabled"] = False
        config_path = self.target / "config/settings.json"
        config_path.parent.mkdir(parents=True)
        config_path.write_text(json.dumps(self.operator_config), encoding="utf-8")
        self.original_config = config_path.read_bytes()
        self.original_manifest = b'{"fixture":"previous installed package"}\n'
        manifest_path = self.target / "docs/FILE_MANIFEST.json"
        manifest_path.parent.mkdir(parents=True)
        manifest_path.write_bytes(self.original_manifest)
        self.retired_originals = {}
        # A combination rehearsal may use actual pre-removal Git blobs. Archives
        # have no Git history and use explicit synthetic content at the same
        # exact retired paths. Neither mode reads installed operator files.
        baseline = os.environ.get("TEST_REMOVED_SOURCE_REF")
        for name in self.manifest.get("removed_files", []):
            data = (subprocess.check_output(["git", "-C", str(ROOT), "show", baseline + ":" + name])
                    if baseline else ("Synthetic retired file: " + name + "\n").encode())
            path = self.target / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(0o755)
            self.retired_originals[name] = data
        self.runtime_files = {
            ".env": b"# Synthetic unissued credential fixture\n",
            ".x-reader.env": b"# Synthetic reader fixture\n",
            ".venv/operator-marker": b"keep existing virtual environment\n",
            "reports/operator-note.json": b'{"retain": "operator history"}\n',
        }
        for name, data in self.runtime_files.items():
            path = self.target / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        self.ledger_path = self.target / "reports/operator.sqlite3"
        self.seed_ledger()
        self.runtime_files["reports/operator.sqlite3"] = self.ledger_path.read_bytes()

    def seed_ledger(self):
        db = Database("sqlite:///" + str(self.ledger_path), initialize=True)
        try:
            db.set_paused(True, "Synthetic operator pause must survive upgrade", NOW)
            for index, status in enumerate(("ready", "queued", "published")):
                text = "Synthetic retained " + status
                post = {
                    "id": "retained-" + status, "topic_id": "topic-" + status,
                    "topic_label": "Synthetic " + status, "text": text,
                    "text_hash": digest(text), "evidence_json": '{"writing_version":"zh-evidence-led-variety-5"}',
                    "quality_score": 92, "value_score": 90,
                    "generated_at": iso(NOW), "expires_at": iso(NOW + timedelta(hours=18)),
                    "status": status, "run_id": "retained-run", "updated_at": iso(NOW),
                    "news_ids": [],
                }
                self.assertTrue(db.add_post(post, NOW))
                if status != "ready":
                    fields = {"due_at": iso(NOW + timedelta(minutes=60 + index * 45)),
                              "buffer_id": "synthetic-buffer-" + status, "submitted_at": iso(NOW)}
                    if status == "published":
                        fields["published_at"] = iso(NOW)
                    db.update_post(post["id"], NOW, **fields)
            db.save_content_job("retained-draft", "retained-policy", "drafted",
                                {"clusters": [], "drafts": [], "fixture": True},
                                NOW + timedelta(hours=18), NOW)
            db.reserve_api("openai", "audit", "gpt-6.1-sol", 0.02, NOW)
            db.defer("openai", NOW, 3600)
            self.ledger_rows = self.read_rows(db)
        finally:
            db.close()

    @staticmethod
    def read_rows(db):
        return {table: db.rows("SELECT * FROM " + table + " ORDER BY 1")
                for table in ("control", "topics", "posts", "content_jobs", "api_usage", "cooldowns")}

    def test_real_package_upgrade_preserves_operator_data_and_keeps_backups(self):
        real_read = Path.read_bytes
        real_write = updater.write_bytes
        protected = {self.target / name for name in self.runtime_files}

        def guarded_read(path):
            if path in protected:
                self.fail("Updater read private runtime data")
            return real_read(path)

        def guarded_write(path, data, mode):
            if path in protected:
                self.fail("Updater wrote private runtime data")
            return real_write(path, data, mode)

        with (patch.object(Path, "read_bytes", guarded_read),
              patch.object(updater, "write_bytes", guarded_write),
              # Full-package coverage checks all real bytes, backups and atomic
              # replacements. Count per-file durability requests here; small
              # updater tests cover real fsync and its failure boundary.
              patch.object(updater.os, "fsync") as synced,
              patch("socket.getaddrinfo", side_effect=AssertionError("offline upgrade attempted network"))):
            result = updater.update(self.source, self.target)

        self.assertEqual(result["status"], "updated")
        self.assertEqual(result["files_updated"], len(self.manifest["files"]) + 1)
        self.assertEqual(synced.call_count, result["files_updated"])
        self.assertEqual(result["api_calls"], 0)
        self.assertFalse(result["credentials_read"])
        self.assertFalse(result["ledgers_changed"])
        upgraded_config = load(self.target / "config/settings.json")
        self.assertEqual(upgraded_config, self.operator_config)
        self.assertEqual(self.operator_config["schedule"]["daily_target"], 10)
        self.assertEqual(self.operator_config["schedule"]["minimum_gap_minutes"], 45)
        quiet = daily_quiet_window(NOW.date(), upgraded_config)
        self.assertEqual(quiet, daily_quiet_window(NOW.date(), self.operator_config))
        self.assertEqual(quiet["duration_minutes"], 5 * 60)
        self.assertEqual((self.target / "docs/FILE_MANIFEST.json").read_bytes(), self.manifest_data)
        for row in self.manifest["files"]:
            if row["path"] != "config/settings.json":
                self.assertEqual((self.target / row["path"]).read_bytes(),
                                 (self.source / row["path"]).read_bytes(), row["path"])
        backup = Path(result["backup_folder"])
        self.assertEqual((backup / "xautoposter/ai.py").read_bytes(), self.original_code)
        self.assertEqual((backup / "config/settings.json").read_bytes(), self.original_config)
        self.assertEqual((backup / "docs/FILE_MANIFEST.json").read_bytes(), self.original_manifest)
        if self.retired_originals:
            self.assertEqual(result["files_removed"], len(self.retired_originals))
            for name, data in self.retired_originals.items():
                self.assertFalse((self.target / name).exists(), name)
                self.assertEqual((backup / name).read_bytes(), data, name)
            with patch.object(updater.os, "fsync") as synced:
                repeated = updater.update(self.source, self.target)
            self.assertEqual(synced.call_count, repeated["files_updated"])
            self.assertEqual(repeated["files_removed"], 0)
        for name, data in self.runtime_files.items():
            self.assertEqual((self.target / name).read_bytes(), data, name)
            self.assertFalse((backup / name).exists(), name)
        db = Database("sqlite:///" + str(self.ledger_path), initialize=False)
        try:
            self.assertEqual(self.read_rows(db), self.ledger_rows)
        finally:
            db.close()
        self.assertEqual(self.ledger_path.read_bytes(), self.runtime_files["reports/operator.sqlite3"])

    def test_tampered_real_package_stops_before_backup_or_writes(self):
        (self.source / "xautoposter/ai.py").write_bytes(b"# tampered real-package payload\n")
        with (patch.object(updater, "write_bytes", side_effect=AssertionError("unexpected update write")),
              patch("socket.getaddrinfo", side_effect=AssertionError("offline upgrade attempted network"))):
            with self.assertRaisesRegex(ValueError, "Update integrity check failed"):
                updater.update(self.source, self.target)
        self.assertFalse((self.target / "upgrade-backups").exists())
        self.assertEqual((self.target / "xautoposter/ai.py").read_bytes(), self.original_code)
        self.assertEqual((self.target / "config/settings.json").read_bytes(), self.original_config)
        self.assertEqual((self.target / "docs/FILE_MANIFEST.json").read_bytes(), self.original_manifest)
        for name, data in self.retired_originals.items():
            self.assertEqual((self.target / name).read_bytes(), data, name)
        for name, data in self.runtime_files.items():
            self.assertEqual((self.target / name).read_bytes(), data, name)

    @unittest.skipUnless(getattr(updater, "RETIRED_COMMENT_FILES", ()),
                         "Retirement rollback belongs to the combined comment-removal package")
    def test_combined_real_package_removal_failure_rolls_back_all_payload_and_data(self):
        names = list(self.retired_originals)
        self.assertEqual(set(names), updater.RETIRED_COMMENT_FILES)
        original_modes = {name: (self.target / name).stat().st_mode & 0o777 for name in names}
        if os.name == "posix":
            self.assertEqual(set(original_modes.values()), {0o755})
        before = {name: (self.target / name).read_bytes() for name in
                  ["pyproject.toml", "xautoposter/cli.py", "xautoposter/ai.py",
                   "config/settings.json", "docs/FILE_MANIFEST.json", *names, *self.runtime_files]}
        real_unlink, failed = Path.unlink, False
        failure_path = self.target / names[len(names) // 2]

        def fail_once(path, *args, **kwargs):
            nonlocal failed
            if path == failure_path and not failed:
                failed = True
                self.assertFalse((self.target / names[0]).exists())
                raise OSError("synthetic mid-removal failure")
            return real_unlink(path, *args, **kwargs)

        with (patch.object(Path, "unlink", fail_once),
              patch.object(updater.os, "fsync") as synced,
              patch("socket.getaddrinfo", side_effect=AssertionError("offline upgrade attempted network")),
              self.assertRaisesRegex(OSError, "mid-removal failure")):
            updater.update(self.source, self.target)
        self.assertTrue(failed)
        # Every incoming payload is written before removal begins. Rollback
        # rewrites all pre-existing package files, including retired files;
        # protected runtime files remain outside both phases.
        restored = len(before) - len(self.runtime_files)
        self.assertEqual(synced.call_count, len(self.manifest["files"]) + 1 + restored)
        for name, data in before.items():
            self.assertEqual((self.target / name).read_bytes(), data, name)
        for name in names:
            self.assertEqual((self.target / name).stat().st_mode & 0o777, original_modes[name])
        for row in self.manifest["files"]:
            if row["path"] not in before:
                self.assertFalse((self.target / row["path"]).exists(), row["path"])


if __name__ == "__main__":
    unittest.main()
