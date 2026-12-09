"""Saved X observations reach isolated previews; fixture APIs only, no real reads."""

import copy
import json
import unittest
from datetime import timedelta
from unittest.mock import patch

import test_news_preview as PREVIEW_FIXTURE
from test_x_trends import API, BODY, KEY, NOW, response, tweet
from xautoposter import news_preview as PREVIEW
from xautoposter.ai import _input_bound
from xautoposter.dashboard import Console
from xautoposter.security import atomic_write
from xautoposter.x_trends import collect_sample, report_to_news


class RankOnlyAI(PREVIEW_FIXTURE.NewsAI):
    """Accept the model probe and record one empty ranking response."""

    def json(self, url, **kwargs):
        result, headers = super().json(url, **kwargs)
        if kwargs.get("payload", {}).get("text", {}).get("format", {}).get("name") == "rank":
            result["output"][0]["content"][0]["text"] = json.dumps({"clusters": []})
        return result, headers


class TrackedPreviewTests(unittest.TestCase):
    def setUp(self):
        PREVIEW_FIXTURE.NewsPreviewTests.setUp(self)
        self.cfg["sources"] = []
        self.cfg["x_tracking"]["enabled"] = True
        self.cfg["ai"]["budget_limits_enabled"] = False

    tearDown = PREVIEW_FIXTURE.NewsPreviewTests.tearDown

    def sample(self, items=None, *, cfg=None, now=NOW, previous=None):
        return collect_sample(cfg or self.cfg, API(response(items)), KEY, now, previous)

    def preview(self, report, *, cfg=None, paid=True, ai=None, now=NOW):
        return PREVIEW.run_preview(cfg or self.cfg, self.root, paid=paid,
                                   source_http=PREVIEW_FIXTURE.PublicRSS(), ai_http=ai or RankOnlyAI(),
                                   clock=lambda: now, max_posts=5, tracking_report=report)

    def rank_data(self, ai):
        payload = next(kwargs["payload"] for _, kwargs in ai.calls if "payload" in kwargs)
        return payload, json.loads(payload["input"][0]["content"])

    def console(self):
        directory = self.root / "config"
        directory.mkdir(exist_ok=True)
        path = directory / "settings.json"
        atomic_write(path, json.dumps(self.cfg, ensure_ascii=False))
        console = Console(path)
        self.addCleanup(console.close)
        return console

    def test_pure_adapter_keeps_sampling_context_separate_from_original(self):
        first = self.sample([tweet(likes=987)])
        second = self.sample([tweet(likes=1007)], now=NOW + timedelta(hours=1), previous=first)
        with (
            patch.object(PREVIEW, "Database", side_effect=AssertionError("database")),
            patch.object(PREVIEW, "read_key", side_effect=AssertionError("credential")),
            patch.object(PREVIEW, "HTTP", side_effect=AssertionError("HTTP")),
        ):
            sources, contexts = PREVIEW.tracked_preview_sources(second, self.cfg, NOW + timedelta(hours=1))
        original_news, original_context = report_to_news(second, self.cfg, NOW + timedelta(hours=1))
        self.assertEqual(len(sources), 1)
        context = contexts[original_news[0]["id"]]
        self.assertEqual(context, {k: v for k, v in original_context[original_news[0]["id"]].items()
                                   if k != "full_text"})
        self.assertEqual(context["metrics"]["likes"], 1007)
        self.assertIsNotNone(context["growth"])
        self.assertEqual(len(context["observations"]), 2)
        self.assertNotIn("full_text", context)
        self.assertIn(BODY, sources[0]["item"]["summary"])
        self.assertNotIn("1007", sources[0]["item"]["summary"])
        self.assertNotIn("987", sources[0]["item"]["summary"])
        self.assertNotIn(KEY, json.dumps((sources, contexts)))

    def test_disabled_missing_expired_invalid_and_changed_scope_are_not_imported(self):
        report = self.sample()
        disabled, changed = copy.deepcopy(self.cfg), copy.deepcopy(self.cfg)
        disabled["x_tracking"]["enabled"] = False
        changed["x_tracking"]["watch_accounts"] = ["another"]
        for cfg, snapshot, now in (
            (disabled, report, NOW), (self.cfg, None, NOW),
            (self.cfg, report, NOW + timedelta(hours=4)),
            (self.cfg, {"status": "sampled", "records": []}, NOW), (changed, report, NOW),
        ):
            with self.subTest(cfg=cfg["x_tracking"]["enabled"], now=now):
                self.assertEqual(PREVIEW.tracked_preview_sources(snapshot, cfg, now), ([], {}))
                with patch.object(PREVIEW, "read_key", side_effect=AssertionError("credential")):
                    result = self.preview(snapshot, cfg=cfg, now=now)
                self.assertEqual(result["status"], "no_recent_news")
                self.assertEqual(result["billable_requests_attempted"], 0)

    def test_real_ranking_input_has_literal_full_original_and_dated_observations(self):
        original = BODY + "\n<script>这段标签内容也是作者原话，必须完整保留。</script>"
        report = self.sample([tweet(text=original, likes=987)])
        ai = RankOnlyAI()
        with patch("xautoposter.x_trends.collect_sample", side_effect=AssertionError("X sampling")):
            result = self.preview(report, ai=ai)
        self.assertEqual(result["status"], "no_selected_topics", result)
        self.assertEqual(result["curated_sources_used"], 1)
        self.assertEqual(result["billable_requests_attempted"], 1)
        payload, data = self.rank_data(ai)
        candidate = data["news"][0]
        self.assertIn(original, candidate["summary"])
        self.assertEqual(candidate["x_context"]["metrics"]["likes"], 987)
        self.assertEqual(candidate["x_context"]["observed_at"], report["observed_at"])
        self.assertIn("不是 X 全站", candidate["x_context"]["scope_notice"])
        self.assertNotIn("full_text", candidate["x_context"])
        self.assertNotIn("987", candidate["summary"])
        self.assertIsNone(candidate["x_context"]["growth"])
        self.assertLessEqual(_input_bound(payload), self.cfg["ai"]["max_input_tokens_bound"])
        self.assertFalse(result["buffer_accessed"])
        self.assertFalse(result["production_database_accessed"])

    def test_updated_sample_changes_signature_without_reusing_older_context(self):
        first = self.sample()
        initial = self.preview(first)
        duplicate_ai = RankOnlyAI()
        duplicate = self.preview(first, ai=duplicate_ai)
        self.assertEqual(duplicate["status"], "already_previewed")
        self.assertEqual(duplicate_ai.calls, [])
        second = self.sample([tweet(likes=70)], now=NOW + timedelta(hours=1), previous=first)
        ai = RankOnlyAI()
        refreshed = self.preview(second, ai=ai, now=NOW + timedelta(hours=1))
        self.assertNotEqual(initial["batch_signature"], refreshed["batch_signature"])
        self.assertEqual(refreshed["billable_requests_attempted"], 1)
        self.assertEqual(self.rank_data(ai)[1]["news"][0]["x_context"]["metrics"]["likes"], 70)

    def test_two_long_originals_fit_one_whole_source_with_the_real_model_frame(self):
        # Use an explicit input cap; the production editorial profile is larger
        # than this class's compact fixture and must not determine this boundary.
        self.cfg["ai"]["max_input_tokens_bound"] = 80_000
        bodies = ["第一条完整原帖。\n" + "完整钱包观察" * 2235,
                  "第二条完整原帖。\n" + "完整钱包观察" * 2235]
        report = self.sample([tweet(str(index + 1), text=body) for index, body in enumerate(bodies)])
        ai = RankOnlyAI()
        result = self.preview(report, ai=ai)
        self.assertEqual(result["status"], "no_selected_topics", result)
        self.assertEqual(result["curated_sources_used"], 2)
        self.assertEqual(result["eligible_news_items"], 1)
        self.assertEqual(result["post_collection_filter_counts"]["model_input_bound"], 1)
        payload, data = self.rank_data(ai)
        self.assertEqual(len(data["news"]), 1)
        self.assertTrue(any(body in data["news"][0]["summary"] for body in bodies))
        self.assertLessEqual(_input_bound(payload), self.cfg["ai"]["max_input_tokens_bound"])

    def test_no_whole_source_fits_stops_before_database_and_credentials_in_collection_mode(self):
        report = self.sample()
        cfg = copy.deepcopy(self.cfg)
        cfg["ai"]["max_input_tokens_bound"] = 1000
        with (
            patch.object(PREVIEW, "Database", side_effect=AssertionError("database")),
            patch.object(PREVIEW, "read_key", side_effect=AssertionError("credential")),
        ):
            result = self.preview(report, cfg=cfg, paid=False)
        self.assertEqual(result["status"], "no_recent_news")
        self.assertEqual(result["post_collection_filter_counts"]["model_input_bound"], 1)
        self.assertEqual(result["eligible_news_items"], 0)

    def test_console_job_passes_only_the_fixed_saved_report_as_internal_input(self):
        console = self.console()
        report = self.sample()
        directory = self.root / "reports"
        directory.mkdir(exist_ok=True)
        atomic_write(directory / "x-trends.json", json.dumps(report, ensure_ascii=False))
        console.jobs["fixture-job"] = {"action": "preview", "state": "queued"}
        with (
            patch("xautoposter.dashboard.run_preview", return_value={}) as run,
            patch("xautoposter.dashboard.save_report"),
            patch("xautoposter.dashboard.public_preview", return_value={"preview_posts": []}),
            patch("xautoposter.dashboard.now_utc", return_value=NOW),
        ):
            console._work("fixture-job", self.cfg, "normal", 1, 5)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.kwargs["tracking_report"], report)
        self.assertEqual(run.call_args.kwargs["curated_sources"], [])
        self.assertEqual(console.jobs["fixture-job"]["state"], "completed")

    def test_console_disabled_does_not_even_read_the_report_and_clients_cannot_supply_context(self):
        self.cfg["x_tracking"]["enabled"] = False
        console = self.console()
        console.jobs["fixture-job"] = {"action": "preview", "state": "queued"}
        with (
            patch.object(console, "_trend_report", side_effect=AssertionError("snapshot read")),
            patch("xautoposter.dashboard.run_preview", return_value={}) as run,
            patch("xautoposter.dashboard.save_report"),
            patch("xautoposter.dashboard.public_preview", return_value={"preview_posts": []}),
        ):
            console._work("fixture-job", self.cfg, "normal", 1, 5)
        self.assertIsNone(run.call_args.kwargs["tracking_report"])
        for key in ("tracking_report", "x_context", "curated_sources"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                console.submit("preview", {"limit": 5, key: {"score": 999}})


if __name__ == "__main__":
    unittest.main()
