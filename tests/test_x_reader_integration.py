"""Credential, console, source and content-flow integration; no live accounts."""

import copy
import io
import json
import os
import stat
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from test_x_cli_tracking import BODY, NOW, Reader, output, record
from xautoposter import cli, x_cli_tracking as TRACK
from xautoposter.collectors import Collector
from xautoposter.config import load, validate
from xautoposter.dashboard import Console
from xautoposter.database import Database
from xautoposter.news_preview import news_signature, tracked_preview_sources
from xautoposter.pipeline import Pipeline
from xautoposter.security import atomic_write
from xautoposter.editorial import POLICY_VERSION
from xautoposter.util import digest
from xautoposter.x_reader_config import read_credentials, save_credentials
from xautoposter.x_reader_preview import collect_preview, reader_overview

COOKIES = {"TWITTER_AUTH_TOKEN": "fixture_auth_read_only", "TWITTER_CT0": "fixture_csrf_read_only"}


class ReaderIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.cfg = load()
        self.cfg["x_tracking"].update(keywords=["钱包"], watch_accounts=[], discovery_mode="keywords")
        self.path = self.root / "config" / "settings.json"
        self.path.parent.mkdir()
        atomic_write(self.path, json.dumps(self.cfg, ensure_ascii=False))

    def sample(self, reader=None, now=NOW, **kwargs):
        with patch.object(TRACK, "now_utc", return_value=now):
            return collect_preview(self.cfg, self.root, now, reader=reader or Reader(), **kwargs)

    def test_private_dedicated_file_does_not_read_general_env_or_change_config(self):
        original = self.path.read_bytes()
        (self.root / ".env").write_text("OPENAI_API_KEY=fixture_other_key\n")
        self.assertEqual(read_credentials(self.root, {}), {})
        save_credentials(self.root, COOKIES)
        self.assertEqual(read_credentials(self.root, {}), COOKIES)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE((self.root / ".x-reader.env").stat().st_mode), 0o600)
        self.assertEqual(self.path.read_bytes(), original)

    def test_disabled_reader_keeps_legacy_preview_ledger_signature(self):
        legacy = copy.deepcopy(self.cfg)
        legacy["sources"] = [s for s in legacy["sources"] if s["kind"] != "x_snapshot"]
        legacy["x_tracking"].pop("backend", None)
        legacy["x_tracking"].pop("agent_reach", None)
        old_data = {"policy_version": POLICY_VERSION,
                    "policy": {k: legacy[k] for k in ("editorial", "collection", "sources")},
                    "news": []}
        old_signature = digest(json.dumps(old_data, sort_keys=True, ensure_ascii=False))
        # PR38 separated writing identity from evidence approval. Verify both
        # contracts; the old assertion predated the already-merged writer prefix.
        from xautoposter.content_strategy import WRITING_VERSION
        from xautoposter.news_preview import approval_signature_matches
        self.assertEqual(news_signature([], self.cfg), WRITING_VERSION + ':' + old_signature)
        self.assertTrue(approval_signature_matches(old_signature, [], self.cfg))
        changed = copy.deepcopy(self.cfg)
        next(s for s in changed["sources"] if s["kind"] == "x_snapshot")["enabled"] = True
        self.assertNotEqual(news_signature([], changed), old_signature)

    def test_credential_format_duplicate_unknown_and_partial_environment_fail_closed(self):
        for fields in ({"TWITTER_AUTH_TOKEN": "fixture_auth_read_only"},
                       {**COOKIES, "BUFFER_API_KEY": "fixture_other_key"},
                       {**COOKIES, "TWITTER_CT0": "not allowed\ncommand"}):
            with self.subTest(fields=list(fields)):
                with self.assertRaises(ValueError):
                    save_credentials(self.root, fields)
        save_credentials(self.root, COOKIES)
        with self.assertRaises(ValueError):
            read_credentials(self.root, {"TWITTER_AUTH_TOKEN": COOKIES["TWITTER_AUTH_TOKEN"]})
        atomic_write(self.root / ".x-reader.env", "TWITTER_CT0=fixture_a\nTWITTER_CT0=fixture_b\n")
        with self.assertRaises(ValueError):
            read_credentials(self.root, {})

    @unittest.skipIf(os.name == "nt", "Windows permissions use filesystem ACLs")
    def test_public_permissions_and_symlink_credentials_are_refused(self):
        save_credentials(self.root, COOKIES)
        path = self.root / ".x-reader.env"
        path.chmod(0o644)
        with self.assertRaises(ValueError):
            read_credentials(self.root, {})
        path.unlink()
        target = self.root / "private-target"
        atomic_write(target, "unchanged")
        path.symlink_to(target)
        with self.assertRaises(ValueError):
            save_credentials(self.root, COOKIES)
        self.assertEqual(target.read_text(), "unchanged")

    def test_readonly_overview_no_files_or_account_access(self):
        with patch("xautoposter.agent_reach_x.ReadOnlyXBackend", side_effect=AssertionError("reader")), \
             patch("xautoposter.x_reader_config.read_credentials", side_effect=AssertionError("credentials")):
            shown = reader_overview(self.cfg, self.root, NOW)
        self.assertIn(shown["status"], ("disabled", "not_sampled"))
        self.assertFalse((self.root / "reports").exists())

    def test_manual_sample_works_when_tracking_disabled_and_keeps_every_gate(self):
        before = copy.deepcopy(self.cfg)
        report, attempt = self.sample()
        self.assertEqual(report["status"], "sampled")
        self.assertTrue(attempt["manual_preview"])
        self.assertEqual(self.cfg, before)
        self.assertEqual(TRACK.cli_report_to_news(report, self.cfg, NOW), ([], {}))
        self.assertFalse((self.root / "reports" / "x-trends.json").exists())

    def test_failure_and_cooldown_retain_success_and_never_relabel_old_as_current(self):
        saved, _ = self.sample()
        encoded = (self.root / "reports" / "x-cli-preview.json").read_bytes()
        later = NOW + timedelta(hours=1)
        bad = Reader(output([], status="rate_limited", reason="rate_limited", completed=0))
        _, attempt = self.sample(bad, now=later)
        self.assertEqual(attempt["status"], "failed")
        self.assertEqual((self.root / "reports" / "x-cli-preview.json").read_bytes(), encoded)
        unused = Reader()
        self.sample(unused, now=later + timedelta(minutes=1))
        self.assertEqual(unused.calls, [])
        shown = reader_overview(self.cfg, self.root, later)
        self.assertEqual(shown["status"], "failed")
        self.assertEqual(shown["last_success_at"], saved["observed_at"])
        self.assertFalse(shown["connection"]["online_verified"])

    def test_manual_snapshot_only_reaches_explicit_preview_with_complete_original(self):
        body = BODY + "\n<script>这是作者的完整原文标签。</script>"
        report, _ = self.sample(Reader(output([record(text=body)])))
        with patch("xautoposter.agent_reach_x.ReadOnlyXBackend", side_effect=AssertionError("network")), \
             patch("xautoposter.news_preview.read_key", side_effect=AssertionError("AI credential")):
            sources, context = tracked_preview_sources(report, self.cfg, NOW)
        self.assertEqual(len(sources), 1)
        self.assertIn(body, sources[0]["item"]["summary"])
        observed = next(iter(context.values()))
        self.assertEqual(observed["observed_at"], report["records"][0]["observed_at"])
        self.assertEqual(observed["hotspot_topic_id"], report["topics"][0]["topic_id"])
        self.assertEqual(tracked_preview_sources(report, self.cfg, NOW + timedelta(hours=4)), ([], {}))

    def test_named_snapshot_source_avoids_fake_api_urls(self):
        cfg = copy.deepcopy(self.cfg)
        source = next(src for src in cfg["sources"] if src["kind"] == "x_snapshot")
        self.assertNotIn("url", source)
        source["url"] = "https://x.com/fake-feed"
        with self.assertRaises(ValueError):
            validate(cfg)

    def test_producer_uses_saved_snapshot_and_preserves_pause_full_text_and_audit_route(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["x_tracking"].update(enabled=True, backend="agent_reach", discovery_mode="keywords")
        source = next(src for src in cfg["sources"] if src["kind"] == "x_snapshot")
        source["enabled"] = True
        cfg["sources"] = [source]
        db = Database("sqlite:///" + str(self.root / "local-test.db"), initialize=True)
        self.addCleanup(db.close)
        paused = db.paused()
        body = BODY + "\n<script>原帖标签保持原样作为数据。</script>"
        reader = Reader(output([record(text=body)]))
        with patch.object(TRACK, "now_utc", return_value=NOW):
            TRACK.run_cli_tracking(cfg, db, reader, NOW)
        self.assertEqual(db.paused(), paused)
        requests = len(reader.calls)
        ai, publisher = Mock(), Mock()
        ai.rank.return_value = []
        transport = Mock()
        transport.request.side_effect = AssertionError("No X/RSS reads needed")
        pipeline = Pipeline(cfg, db, Collector(transport, cfg), ai, publisher, transport)
        pipeline.generate(NOW, "isolated-fixture", 1, {"generated": 0})
        self.assertEqual(len(reader.calls), requests)
        candidate = ai.rank.call_args.args[0][0]
        self.assertIn(body, candidate["summary"])
        self.assertIn("不是独立事实核验", candidate["summary"])
        self.assertIn("hotspot_topic_id", candidate["x_context"])
        publisher.assert_not_called()
        self.assertEqual(db.paused(), paused)

    def test_collection_lock_is_independent_and_mutually_exclusive(self):
        url = "sqlite:///" + str(self.root / "leases.db")
        db, other = Database(url, initialize=True), Database(url)
        self.addCleanup(db.close)
        self.addCleanup(other.close)
        with db.lock() as publishing:
            self.assertTrue(publishing)
            with other.tracking_lock() as collecting:
                self.assertTrue(collecting)
                with db.tracking_lock() as duplicate:
                    self.assertFalse(duplicate)

    def test_keyless_cli_and_cloud_gates_never_read_general_env_or_publish(self):
        for args in (("x-reader-check",), ("x-collect-preview",), ("track-x-agent-reach", "--live-read")):
            with self.subTest(command=args[0]), redirect_stdout(io.StringIO()) as out, \
                 patch.object(cli, "read_env", side_effect=AssertionError("general .env")), \
                 patch.object(cli, "Database", side_effect=AssertionError("production DB")), \
                 patch.object(cli, "publisher", side_effect=AssertionError("Buffer")), \
                 patch.object(cli, "OpenAI", side_effect=AssertionError("OpenAI")), \
                 patch.dict(os.environ, {}, clear=True):
                code = cli.main(["--config", str(self.path), *args])
            self.assertEqual(code, 0, out.getvalue())
            self.assertNotIn(COOKIES["TWITTER_AUTH_TOKEN"], out.getvalue())
            self.assertNotIn(COOKIES["TWITTER_CT0"], out.getvalue())

    def test_latest_failed_manual_sample_is_not_used_by_explicit_ai_console_preview(self):
        self.sample()
        later = NOW + timedelta(hours=1)
        self.sample(Reader(output([], status="rate_limited", reason="rate_limited", completed=0)), now=later)
        console = Console(self.path)
        self.addCleanup(console.close)
        with patch("xautoposter.dashboard.now_utc", return_value=later), \
             patch("xautoposter.dashboard.run_preview", return_value={"status": "fixture_no_news"}) as ai, \
             patch("xautoposter.dashboard.save_report"), \
             patch("xautoposter.dashboard.public_preview", side_effect=lambda result: result):
            created = console.submit("preview", {"limit": 1})
            console.executor.shutdown(wait=True)
            job = console.job(created["id"])
        self.assertEqual(job["state"], "completed")
        self.assertIsNone(ai.call_args.kwargs["tracking_report"])
        self.assertEqual(ai.call_args.kwargs["curated_sources"], [])

    def test_updater_never_accepts_x_credentials_or_reader_venv_paths(self):
        from scripts.update_local import safe_path
        for relative in (".x-reader.env", ".x-reader.env.backup", ".x-reader.env.lock",
                         ".venv-x-reader/lib/credential-store.py"):
            with self.subTest(path=relative), self.assertRaises(ValueError):
                safe_path(self.root, relative)

    def test_console_x_job_excludes_command_inputs_and_rechecks_age(self):
        console = Console(self.path)
        self.addCleanup(console.close)
        for options in ({"query": "bad"}, {"cookies": COOKIES}, {"command": "twitter post"}):
            with self.assertRaises(ValueError):
                console.submit("x_collect", options)
        original = self.path.read_bytes()
        with patch("xautoposter.x_reader_config.read_credentials", return_value={}), \
             patch("xautoposter.agent_reach_x.ReadOnlyXBackend", return_value=Reader()), \
             patch.object(TRACK, "now_utc", return_value=NOW), \
             patch("xautoposter.dashboard.now_utc", return_value=NOW), \
             patch("xautoposter.dashboard.run_preview", side_effect=AssertionError("AI preview")), \
             patch("xautoposter.dashboard.Database", side_effect=AssertionError("DB")):
            created = console.submit("x_collect", {})
            console.executor.shutdown(wait=True)
            fresh = console.job(created["id"])
        self.assertEqual(fresh["state"], "completed", fresh)
        self.assertEqual(fresh["result"]["status"], "sampled")
        with patch("xautoposter.dashboard.now_utc", return_value=NOW + timedelta(hours=4)):
            old = console.job(created["id"])
        self.assertEqual(old["result"]["status"], "expired")
        self.assertEqual(old["result"]["records"], [])
        self.assertEqual(self.path.read_bytes(), original)
        self.assertNotIn("baseline", json.dumps(console.history()))


@unittest.skipUnless(os.environ.get("TEST_DATABASE_URL"), "Dedicated CI PostgreSQL required")
class TrackingPostgresIntegration(unittest.TestCase):
    def test_tracking_lock_does_not_block_publisher(self):
        url = os.environ["TEST_DATABASE_URL"]
        if urlsplit(url).hostname not in {"localhost", "127.0.0.1", "postgres"}:
            self.skipTest("Only a throwaway local CI PostgreSQL is allowed")
        db, other = Database(url, initialize=True), Database(url)
        try:
            with db.lock() as publishing:
                self.assertTrue(publishing)
                with other.tracking_lock() as collecting:
                    self.assertTrue(collecting)
                    with db.transaction():
                        db.execute("SET LOCAL lock_timeout='500ms'")
                        db.execute("SELECT pg_advisory_xact_lock(739102446)")
                    with db.tracking_lock() as duplicate:
                        self.assertFalse(duplicate)
        finally:
            other.close()
            db.close()
