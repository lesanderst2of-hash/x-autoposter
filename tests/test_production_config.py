"""Approved cloud opt-in without changing offline defaults or calling accounts."""

import copy
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from test_x_cli_tracking import NOW, Reader, output
from test_x_pipeline_safety import OfflineSources
from xautoposter import x_cli_tracking as TRACK
from xautoposter.config import load
from xautoposter.database import Database
from xautoposter.demo import FixtureBuffer, news_fixtures
from xautoposter.pipeline import Pipeline
from xautoposter.production_config import build_production_config, main
from xautoposter.x_policy import collection_only_profile


ON = {"version": 1, "x_snapshot_publishing": True}
OFF = {"version": 1, "x_snapshot_publishing": False}


class ProductionConfigTests(unittest.TestCase):
    def setUp(self):
        self.base = load()

    def test_only_three_approved_fields_change_and_input_is_untouched(self):
        before = copy.deepcopy(self.base)
        actual = build_production_config(self.base, ON)
        expected = copy.deepcopy(before)
        expected["x_tracking"].update(enabled=True, backend="agent_reach")
        next(source for source in expected["sources"] if source["id"] == "x-public-snapshot")["enabled"] = True
        self.assertEqual(actual, expected)
        self.assertEqual(self.base, before)
        self.assertEqual(actual["editorial"]["min_quality_score"], 70)
        self.assertEqual(actual["editorial"]["min_value_score"], 65)
        self.assertIs(actual["editorial"]["allow_attributed_reposts"], True)
        self.assertIs(actual["editorial"]["include_source_media"], True)
        self.assertEqual(actual["schedule"]["daily_target"], 10)
        self.assertEqual(actual["ai"], before["ai"])

    def test_disabled_profile_preserves_base_and_no_aliasing(self):
        cfg = build_production_config(self.base, OFF)
        self.assertEqual(cfg, self.base)
        cfg["x_tracking"]["keywords"].append("independent copy")
        self.assertNotEqual(cfg, self.base)

    def test_missing_unknown_or_non_boolean_profile_is_rejected(self):
        bad = [None, {}, {**ON, "extra": True}, {**ON, "version": True},
               {**ON, "version": 2}, {**ON, "x_snapshot_publishing": "true"}]
        for profile in bad:
            with self.subTest(profile=profile), self.assertRaises(ValueError):
                build_production_config(self.base, profile)

    def test_missing_snapshot_source_fails_closed(self):
        self.base["sources"] = [source for source in self.base["sources"]
                                if source["id"] != "x-public-snapshot"]
        with self.assertRaises(ValueError):
            build_production_config(self.base, ON)

    def test_reader_profile_matches_enabled_publishing_tracker_exactly(self):
        cfg = build_production_config(self.base, ON)
        reader = collection_only_profile(self.base)
        self.assertEqual(cfg["x_tracking"], reader["x_tracking"])
        self.assertFalse(next(source for source in reader["sources"]
                              if source["kind"] == "x_snapshot")["enabled"])
        self.assertNotEqual(Pipeline(self.base, *(Mock() for _ in range(5))).policy_hash(),
                            Pipeline(cfg, *(Mock() for _ in range(5))).policy_hash())

    def test_keyless_builder_writes_separate_valid_file_and_safe_summary(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base, manifest, target = root / "settings.json", root / "profile.json", root / "effective.json"
            base.write_text(json.dumps(self.base, ensure_ascii=False), encoding="utf-8")
            manifest.write_text(json.dumps(ON), encoding="utf-8")
            saved = base.read_bytes()
            out = io.StringIO()
            with redirect_stdout(out), patch("socket.socket", side_effect=AssertionError("network forbidden")):
                code = main(["--base", str(base), "--profile", str(manifest), "--output", str(target)])
            self.assertEqual(code, 0)
            self.assertEqual(load(target), build_production_config(self.base, ON))
            self.assertEqual(base.read_bytes(), saved)
            summary = json.loads(out.getvalue())
            self.assertEqual(summary["status"], "production_config_ready")
            self.assertTrue(summary["x_snapshot_source_enabled"])
            self.assertEqual(summary["network_calls"], 0)
            self.assertNotIn(str(root), out.getvalue())
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main(["--base", str(base), "--profile", str(manifest),
                                       "--output", str(base)]), 2)
            self.assertEqual(base.read_bytes(), saved)

    def test_committed_manifest_and_workflow_use_the_same_runtime_config(self):
        manifest = json.loads(Path("config/production-profile.json").read_text(encoding="utf-8"))
        cfg = build_production_config(self.base, manifest)
        self.assertEqual(cfg["x_tracking"]["enabled"], manifest["x_snapshot_publishing"])
        workflow = Path(".github/workflows/autopost.yml").read_text(encoding="utf-8")
        self.assertIn('python -m xautoposter.production_config --output "$RUNNER_TEMP/x-production-settings.json"', workflow)
        for command in ("run", "preflight"):
            self.assertIn('python -m xautoposter --config "$RUNNER_TEMP/x-production-settings.json" ' + command, workflow)
        self.assertNotIn("TWITTER_AUTH_TOKEN", workflow)
        self.assertNotIn("TWITTER_CT0", workflow)


class ProductionSnapshotIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.base = load()
        self.cfg = build_production_config(self.base, ON)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Database("sqlite:///" + str(Path(self.temp.name) / "production.db"), initialize=True)
        self.addCleanup(self.db.close)
        self.collector = OfflineSources()
        self.ai, self.publisher, self.http = Mock(), FixtureBuffer(), Mock()
        self.ai.rank.return_value = []
        self.pipeline = Pipeline(self.cfg, self.db, self.collector, self.ai, self.publisher, self.http)

    def collect(self):
        with patch.object(TRACK, "now_utc", return_value=NOW):
            TRACK.run_cli_tracking(collection_only_profile(self.base), self.db, Reader(output(), output([]), output([]), output([])), NOW,
                                   run_id="production-profile-fixture")

    def test_independent_reader_snapshot_reaches_production_ranking(self):
        self.collect()
        stats = {"generated": 0}
        self.pipeline.generate(NOW, "production-ranking", 1, stats)
        # The single original is already the whole ranking frame. Never pay
        # to repeat the identical request or confuse it with publication.
        self.ai.rank.assert_called_once()
        news = self.ai.rank.call_args.args[0]
        self.assertTrue(news)
        self.assertTrue(all(item["source_id"] == "x-public-snapshot" for item in news))
        self.assertNotIn("fallback_rank_attempted", stats)
        self.assertEqual(stats["selected_topics"], 0)
        self.assertGreater(stats["x_trend_candidates"], 0)
        self.ai.compose.assert_not_called()
        self.ai.audit.assert_not_called()
        self.assertEqual(self.publisher.create_calls, 0)

    def test_expired_snapshot_is_not_used_or_refreshed_by_publisher(self):
        self.collect()
        stats = {"generated": 0}
        self.pipeline.generate(NOW + timedelta(hours=4), "expired-snapshot", 1, stats)
        self.assertEqual(stats["x_trend_candidates"], 0)
        self.ai.rank.assert_not_called()
        self.assertEqual(self.publisher.create_calls, 0)

    def test_rss_can_continue_without_an_x_snapshot(self):
        item = news_fixtures(NOW, count=1)[0]
        item.update(source_id="odaily-newsflash", publisher="Odaily星球日报", trust=0.8, primary_source=0)
        self.collector.rss = [item]
        self.pipeline.generate(NOW, "rss-fallback", 1, {"generated": 0})
        self.ai.rank.assert_called_once()
        self.assertEqual([row["source_id"] for row in self.ai.rank.call_args.args[0]], ["odaily-newsflash"])
        self.assertEqual(self.publisher.create_calls, 0)
