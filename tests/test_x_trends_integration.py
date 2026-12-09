"""Read tracking integration with fixture APIs and isolated SQLite only."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from test_x_trends import API, BODY, KEY, NOW, response, tweet
from xautoposter import cli
from xautoposter.ai import OpenAI, RANK, RANK_INSTRUCTION, _input_bound, request_payload
from xautoposter.config import load
from xautoposter.database import Database
from xautoposter.pipeline import Pipeline
from xautoposter.util import iso
from xautoposter.x_trends import SOURCE_ID, collect_sample, report_to_news, run_tracking


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.cfg = load()
        self.cfg["x_tracking"]["enabled"] = True
        self.cfg["sources"] = []
        self.db = Database("sqlite:///" + str(self.root / "test.db"), initialize=True)
        self.collector = Mock(errors=[], diagnostics=[])
        self.collector.collect.return_value = []
        self.ai = Mock()
        self.ai.rank.return_value = []
        self.pipeline = Pipeline(self.cfg, self.db, self.collector, self.ai, Mock(), Mock())

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def sample(self, items=None, now=NOW):
        return collect_sample(self.cfg, API(response(items)), KEY, now)

    def ingest(self, report):
        news, context = report_to_news(report, self.cfg, NOW)
        self.db.add_news(news, NOW)
        return news, context

    def test_producer_reads_durable_snapshot_without_x_requests(self):
        api = API(response())
        report = run_tracking(self.cfg, self.db, api, KEY, NOW)
        self.assertEqual(report["status"], "sampled")
        stats = {"generated": 0}
        self.pipeline.generate(NOW, "fixture-production", 1, stats)
        self.assertEqual(len(api.calls), 1)
        self.assertEqual(stats["x_trend_candidates"], 1)
        candidate = self.ai.rank.call_args.args[0][0]
        self.assertIn(BODY, candidate["summary"])
        self.assertEqual(candidate["x_context"]["observed_at"], iso(NOW))
        self.assertEqual(candidate["x_context"]["metrics"]["likes"], 30)
        self.assertNotIn("full_text", candidate["x_context"])
        row = self.db.one("SELECT * FROM news")
        self.assertEqual(row["source_id"], SOURCE_ID)
        self.assertNotIn("x_context", row)
        self.pipeline.publisher.assert_not_called()

    def test_full_queue_does_not_collect_or_read_snapshot(self):
        with patch("xautoposter.pipeline.load_snapshot", side_effect=AssertionError("snapshot")):
            self.pipeline.generate(NOW, "fixture", 0, {})
        self.collector.collect.assert_not_called()
        self.ai.rank.assert_not_called()

    def test_stale_snapshot_is_not_used_by_producer(self):
        run_tracking(self.cfg, self.db, API(response()), KEY, NOW)
        self.pipeline.generate(NOW + timedelta(hours=4), "later", 1, {"generated": 0})
        self.ai.rank.assert_not_called()

    def test_changed_watch_pool_invalidates_snapshot(self):
        run_tracking(self.cfg, self.db, API(response()), KEY, NOW)
        self.cfg["x_tracking"]["watch_accounts"] = ["another"]
        self.pipeline.generate(NOW, "different", 1, {"generated": 0})
        self.ai.rank.assert_not_called()

    def test_current_ids_are_filtered_before_database_limit(self):
        self.cfg["x_tracking"]["max_results"] = 100
        old, _ = self.ingest(self.sample([tweet(str(i), created=NOW - timedelta(minutes=5))
                                        for i in range(1, 31)]))
        self.assertEqual(len(old), 30)
        self.cfg["x_tracking"]["max_results"] = 10
        current, context = self.ingest(self.sample([tweet("99999", likes=800)]))
        candidates = self.pipeline.fresh_candidates(NOW, context)
        self.assertEqual([n["id"] for n in candidates], [current[0]["id"]])

    def test_used_and_evaluated_originals_are_not_reopened(self):
        news, context = self.ingest(self.sample([tweet("1"), tweet("2")]))
        self.db.mark_evaluated([news[0]["id"]], NOW)
        self.db.execute("UPDATE news SET used=1 WHERE id=?", (news[1]["id"],))
        self.assertEqual(self.pipeline.fresh_candidates(NOW, context), [])

    def test_edited_original_uses_current_complete_body_without_overwriting_ledger(self):
        news, _ = self.ingest(self.sample())
        changed = BODY + "\n当前作者补充：<script>代码标签也是原文的一部分。</script>"
        _, context = self.ingest(self.sample([tweet(text=changed, likes=70)]))
        candidate = self.pipeline.fresh_candidates(NOW, context)[0]
        self.assertIn(changed, candidate["summary"])
        self.assertEqual(candidate["x_context"]["metrics"]["likes"], 70)
        self.assertNotIn("当前作者补充", self.db.one("SELECT summary FROM news WHERE id=?",
                                                 (news[0]["id"],))["summary"])

    def test_long_originals_fit_real_ranking_frame_without_truncation(self):
        body = "完整钱包观察" * 2235  # 13,410 Chinese characters each.
        news, context = self.ingest(self.sample([tweet("1", text=body), tweet("2", text=body)]))
        self.assertEqual(len(news), 2)
        candidates = self.pipeline.fresh_candidates(NOW, context)
        self.assertEqual(len(candidates), 1)
        self.assertIn(body, candidates[0]["summary"])
        payload = request_payload(self.cfg, "rank", RANK_INSTRUCTION,
                                  {"editorial": self.cfg["editorial"], "news": candidates,
                                   "recent_posts": [], "now": iso(NOW)}, RANK)
        self.assertLessEqual(_input_bound(payload), self.cfg["ai"]["max_input_tokens_bound"])
        capture = Mock()
        capture.json.side_effect = RuntimeError("fixture reached transport")
        with self.assertRaises(RuntimeError):
            OpenAI(KEY, capture, self.db, self.cfg).rank(candidates, [], NOW)
        self.assertEqual(capture.json.call_count, 1)

    def test_dynamic_metrics_do_not_change_approval_policy(self):
        before = self.pipeline.policy_hash()
        self.ingest(self.sample())
        self.ingest(self.sample([tweet(likes=900)]))
        self.assertEqual(self.pipeline.policy_hash(), before)
        self.cfg["x_tracking"]["watch_accounts"] = ["another"]
        self.assertNotEqual(self.pipeline.policy_hash(), before)

    def test_x_expiry_uses_sampling_window_rss_keeps_news_window(self):
        _, context = self.ingest(self.sample())
        candidate = self.pipeline.fresh_candidates(NOW, context)[0]
        self.assertEqual(self.pipeline.news_expiry(candidate), NOW + timedelta(hours=3))
        ordinary = {"published_at": iso(NOW - timedelta(hours=1)), "source_id": "rss"}
        self.assertEqual(self.pipeline.news_expiry(ordinary), NOW + timedelta(hours=17))

    def test_resume_checkpoint_expires_with_hotspot_sample(self):
        run_tracking(self.cfg, self.db, API(response()), KEY, NOW)
        self.ai.rank.side_effect = RuntimeError("fixture rank interrupted")
        with self.assertRaises(RuntimeError):
            self.pipeline.generate(NOW, "fixture", 1, {"generated": 0})
        job = self.db.one("SELECT * FROM content_jobs")
        self.assertEqual(job["expires_at"], iso(NOW + timedelta(hours=3)))
        self.ai.rank.reset_mock(side_effect=True)
        self.pipeline.generate(NOW + timedelta(hours=4), "later", 1, {"generated": 0})
        self.ai.rank.assert_not_called()
        self.assertEqual(self.db.one("SELECT status FROM content_jobs")["status"], "discarded")

    def test_partial_tracker_config_uses_default_sample_expiry(self):
        self.cfg["x_tracking"] = {"enabled": True}
        _, context = self.ingest(self.sample())
        candidate = self.pipeline.fresh_candidates(NOW, context)[0]
        self.assertEqual(self.pipeline.news_expiry(candidate), NOW + timedelta(hours=3))


class CLIGates(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.cfg = load()
        self.path = self.root / "settings.json"
        self.report = self.root / "x-trends.json"

    def tearDown(self):
        self.temp.cleanup()

    def run_cli(self, paid=False):
        self.path.write_text(json.dumps(self.cfg, ensure_ascii=False))
        output = io.StringIO()
        args = ["--config", str(self.path), "track-x", "--report", str(self.report)]
        if paid:
            args.append("--paid")
        with redirect_stdout(output), patch("xautoposter.cli.now_utc", return_value=NOW):
            code = cli.main(args)
        return code, json.loads(output.getvalue())

    def test_disabled_both_modes_do_not_read_env_database_or_http(self):
        for paid in (False, True):
            with (
                self.subTest(paid=paid),
                patch("xautoposter.cli.read_env", side_effect=AssertionError("env")),
                patch("xautoposter.cli.Database", side_effect=AssertionError("db")),
                patch("xautoposter.cli.HTTP", side_effect=AssertionError("http")),
            ):
                code, output = self.run_cli(paid)
            self.assertEqual((code, output["status"]), (0, "disabled"))
            self.assertFalse(self.report.exists())

    def test_enabled_keyless_status_does_not_read_credentials(self):
        self.cfg["x_tracking"]["enabled"] = True
        with patch("xautoposter.cli.read_env", side_effect=AssertionError("env")):
            code, output = self.run_cli()
        self.assertEqual((code, output["status"]), (0, "not_sampled"))

    def test_runtime_gate_prevents_api_and_database(self):
        self.cfg["x_tracking"]["enabled"] = True
        with (patch.dict(os.environ, {}, clear=True), patch("xautoposter.cli.read_env"),
              patch("xautoposter.cli.Database", side_effect=AssertionError("db")),
              patch("xautoposter.cli.HTTP", side_effect=AssertionError("http"))):
            code, output = self.run_cli(True)
        self.assertEqual((code, output["status"]), (0, "runtime_gate_disabled"))

    def test_missing_token_records_status_without_db_or_api(self):
        self.cfg["x_tracking"]["enabled"] = True
        with (patch.dict(os.environ, {"X_TRACKER_ENABLED": "true"}, clear=True),
              patch("xautoposter.cli.read_env"),
              patch("xautoposter.cli.Database", side_effect=AssertionError("db")),
              patch("xautoposter.cli.HTTP", side_effect=AssertionError("http"))):
            code, output = self.run_cli(True)
        self.assertEqual((code, output["status"]), (2, "missing_credentials"))
        self.assertEqual(json.loads(self.report.read_text())["requests_attempted"], 0)

    def test_fixture_sample_logs_only_statistics_and_closes_db(self):
        self.cfg["x_tracking"]["enabled"] = True
        api = API(response())
        db = Database("sqlite:///" + str(self.root / "fixture.db"), initialize=True)
        with (patch.dict(os.environ, {"X_TRACKER_ENABLED": "true", "SOURCE_X_BEARER_TOKEN": KEY,
                                     "DATABASE_URL": "fixture-not-a-real-service"}, clear=True),
              patch("xautoposter.cli.read_env"), patch("xautoposter.cli.Database", return_value=db),
              patch("xautoposter.cli.HTTP", return_value=api)):
            code, output = self.run_cli(True)
        self.assertEqual((code, output["status"]), (0, "sampled"))
        self.assertNotIn(BODY, json.dumps(output, ensure_ascii=False))
        self.assertNotIn(KEY, self.report.read_text())
        self.assertIn(BODY, self.report.read_text())
        self.assertEqual(len(api.calls), 1)
        with self.assertRaises(Exception):
            db.rows("SELECT * FROM runs")


if __name__ == "__main__":
    unittest.main()
