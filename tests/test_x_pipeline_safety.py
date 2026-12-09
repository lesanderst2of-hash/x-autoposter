"""New backend recovery/submission gates, using local DB and fake AI/Buffer."""

import copy
import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from test_x_cli_tracking import BODY, NOW, Reader, output, record
from xautoposter import x_cli_tracking as TRACK
from xautoposter.config import load
from xautoposter.content_strategy import WRITING_VERSION
from xautoposter.database import Database
from xautoposter.demo import FixtureBuffer, news_fixtures
from xautoposter.editorial import POLICY_VERSION
from xautoposter.pipeline import Pipeline
from xautoposter.util import digest, iso
from xautoposter.x_policy import effective_policy_config


class OfflineSources:
    def __init__(self):
        self.rss, self.snapshots, self.errors, self.diagnostics = [], {}, [], []

    def set_snapshot(self, source_id, news):
        self.snapshots[source_id] = copy.deepcopy(news)

    def collect(self, now):
        return copy.deepcopy(self.rss + [row for rows in self.snapshots.values() for row in rows])


class PipelineXStateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Database("sqlite:///" + str(Path(self.temp.name) / "fixture.db"), initialize=True)
        self.addCleanup(self.db.close)
        self.cfg = load()
        self.cfg["x_tracking"].update(enabled=True, backend="agent_reach", discovery_mode="keywords", keywords=["钱包"], watch_accounts=[])
        source = next(src for src in self.cfg["sources"] if src["kind"] == "x_snapshot")
        source["enabled"] = True
        rss = {"id": "fixture", "kind": "rss", "enabled": True, "url": "https://fixture.example/rss",
               "allowed_domains": ["fixture.example"], "trust": 0.95, "primary": True, "publisher": "Fixture RSS"}
        self.cfg["sources"] = [source, rss]
        self.collector = OfflineSources()
        self.ai, self.publisher, self.http = Mock(), FixtureBuffer(), Mock()
        self.ai.rank.return_value = []
        self.ai.compose.return_value = []
        self.pipeline = Pipeline(self.cfg, self.db, self.collector, self.ai, self.publisher, self.http)
        self.sample = self.track(Reader())
        news, context = TRACK.cli_report_to_news(self.sample, self.cfg, NOW)
        self.news = news[0]
        self.news["x_context"] = {key: value for key, value in context[self.news["id"]].items() if key != "full_text"}
        self.cluster = {"key": "fixture wallet event", "label": "钱包恢复流程", "topic_id": digest("fixture wallet event"),
                        "news_ids": [self.news["id"]], "news": [self.news], "value_score": 90,
                        "relevant": True, "timely": True, "reliable": True}
        self.draft = {"key": self.cluster["key"],
                      "body": "钱包的恢复说明终于把步骤摆出来了，我更想知道普通用户换设备时能不能看懂。说明写清楚之后，还得看异常情况有没有解释。",
                      "claims": [{"source_id": self.news["id"], "statement": "作者讨论钱包账户恢复流程。", "quote": BODY[:25]}]}

    def track(self, reader, now=NOW, run_id="sample"):
        with patch.object(TRACK, "now_utc", return_value=now):
            return TRACK.run_cli_tracking(self.cfg, self.db, reader, now, run_id=run_id)

    def fail_reader(self, now=NOW + timedelta(minutes=5), run_id="failed"):
        reader = Reader(doctor={"status": "missing_credentials", "reason": "explicit_credentials_required"})
        return self.track(reader, now, run_id)

    def seed_job(self, stage):
        self.db.add_news([{key: value for key, value in self.news.items() if key != "x_context"}], NOW)
        payload = {"news": [copy.deepcopy(self.news)]} if stage == "collected" else {"clusters": [copy.deepcopy(self.cluster)]}
        if stage == "drafted":
            payload["drafts"] = [copy.deepcopy(self.draft)]
        self.db.save_content_job("cached", self.pipeline.content_config_hash(), stage, payload,
                                 NOW + timedelta(hours=3), NOW)

    def seed_post(self, post_id="ready-one", status="ready", topic_key="fixture post", news=None):
        news = copy.deepcopy(news or self.news)
        post = {"id": post_id, "topic_id": digest(topic_key), "topic_label": "钱包恢复流程",
                "text": "钱包恢复流程里，帮助说明要让普通用户看懂。" + topic_key,
                "text_hash": digest(post_id),
                "evidence_json": json.dumps({"policy_hash": self.pipeline.policy_hash(), "claims": [], "news": [news],
                                              "hotspot_topic_ids": [news["x_context"]["hotspot_topic_id"]]}, ensure_ascii=False),
                "quality_score": 90, "value_score": 90, "generated_at": iso(NOW),
                "expires_at": iso(NOW + timedelta(hours=3)), "status": status, "run_id": "fixture",
                "updated_at": iso(NOW), "news_ids": []}
        self.assertTrue(self.db.add_post(post, NOW))
        return post

    def test_each_cached_stage_with_failed_reader_is_retired_before_any_x_ai(self):
        for stage in ("collected", "selected", "drafted"):
            with self.subTest(stage=stage):
                self.db.execute("DELETE FROM content_jobs")
                self.seed_job(stage)
                self.fail_reader(run_id="failed-" + stage)
                self.ai.reset_mock()
                stats = {"generated": 0}
                self.pipeline.generate(NOW + timedelta(minutes=5), "producer", 1, stats)
                self.ai.rank.assert_not_called()
                self.ai.compose.assert_not_called()
                self.ai.audit.assert_not_called()
                self.assertEqual(self.db.one("SELECT status FROM content_jobs WHERE id='cached'")["status"], "discarded")
                self.assertGreater(stats["x_checkpoint_invalidated"], 0)

    def test_rss_fresh_candidates_continue_after_x_checkpoint_is_discarded(self):
        self.seed_job("selected")
        later = NOW + timedelta(minutes=5)
        self.fail_reader(later)
        rss = news_fixtures(later, count=1)
        self.collector.rss = rss
        self.pipeline.generate(later, "rss-producer", 1, {"generated": 0})
        ranked = self.ai.rank.call_args.args[0]
        self.assertEqual([item["source_id"] for item in ranked], ["fixture"])
        self.ai.compose.assert_not_called()
        self.assertEqual(self.db.paused()["paused"], 1)

    def test_valid_selected_checkpoint_can_resume_without_repeat_ranking(self):
        self.seed_job("selected")
        self.pipeline.generate(NOW, "producer", 1, {"generated": 0})
        self.ai.rank.assert_not_called()
        self.ai.compose.assert_called_once()

    def test_changed_statement_in_cached_checkpoint_is_discarded_before_ai(self):
        self.seed_job("drafted")
        payload = json.loads(self.db.one("SELECT payload_json FROM content_jobs WHERE id='cached'")["payload_json"])
        payload["clusters"][0]["news"][0]["summary"] += " 这段文字并不在已保存的原帖中。"
        self.db.execute("UPDATE content_jobs SET payload_json=? WHERE id='cached'", (json.dumps(payload, ensure_ascii=False),))
        self.pipeline.generate(NOW, "producer", 1, {"generated": 0})
        self.ai.compose.assert_not_called()
        self.ai.audit.assert_not_called()
        self.assertEqual(self.db.one("SELECT status FROM content_jobs WHERE id='cached'")["status"], "discarded")

    def test_stale_dated_observation_rejected_even_if_edited_job_expiry_is_extended(self):
        self.seed_job("selected")
        later = NOW + timedelta(hours=4)
        self.track(Reader(output([record(observed=later)])), later, "fresh")
        self.db.execute("UPDATE content_jobs SET expires_at=? WHERE id='cached'", (iso(later + timedelta(hours=1)),))
        self.pipeline.generate(later, "producer", 1, {"generated": 0})
        self.ai.compose.assert_not_called()
        self.ai.audit.assert_not_called()
        self.assertEqual(self.db.one("SELECT status FROM content_jobs WHERE id='cached'")["status"], "discarded")

    def test_failure_after_rank_prevents_compose(self):
        later = NOW + timedelta(minutes=5)
        self.pipeline.clock = lambda: later
        def rank(*args):
            self.fail_reader(later)
            return [{key: value for key, value in self.cluster.items() if key not in {"news", "topic_id"}}]
        self.ai.rank.side_effect = rank
        self.pipeline.generate(NOW, "producer", 1, {"generated": 0})
        self.ai.compose.assert_not_called()
        self.ai.audit.assert_not_called()
        self.assertEqual(self.db.one("SELECT status FROM content_jobs")["status"], "discarded")

    def test_failure_after_compose_prevents_audit(self):
        self.seed_job("selected")
        later = NOW + timedelta(minutes=5)
        self.pipeline.clock = lambda: later
        def compose(*args):
            self.fail_reader(later)
            return [copy.deepcopy(self.draft)]
        self.ai.compose.side_effect = compose
        self.pipeline.generate(NOW, "producer", 1, {"generated": 0})
        self.ai.audit.assert_not_called()
        self.assertEqual(self.db.posts(["ready"]), [])

    def test_failure_after_audit_prevents_creating_ready_record(self):
        self.seed_job("drafted")
        later = NOW + timedelta(minutes=5)
        self.pipeline.clock = lambda: later
        def audit(*args):
            self.fail_reader(later)
            return [{"key": self.cluster["key"], "quality_score": 90,
                     "all_facts_supported": True, "safe": True, "original": True, "relevant": True,
                     "duplicate": False, "style_issue": "none"}]
        self.ai.audit.side_effect = audit
        self.pipeline.generate(NOW, "producer", 1, {"generated": 0})
        self.ai.audit.assert_called_once()
        self.assertEqual(self.db.posts(["ready"]), [])
        self.assertEqual(self.db.one("SELECT status FROM content_jobs WHERE id='cached'")["status"], "discarded")

    def test_own_ready_occupancy_does_not_reject_itself(self):
        post = self.seed_post()
        self.assertTrue(TRACK.load_cli_snapshot(self.db, self.cfg, NOW)["topics"][0]["history_match"])
        self.assertIsNone(self.pipeline.post_policy_reason(post, NOW))

    def test_resampled_own_occupancy_is_removed_only_for_its_submission_check(self):
        post = self.seed_post()
        later = NOW + timedelta(hours=2)
        new_sample = self.track(Reader(output([record(observed=later)])), later, "resample")
        self.assertTrue(new_sample["topics"][0]["history_match"])
        self.assertEqual(TRACK.cli_report_to_news(new_sample, self.cfg, later), ([], {}))
        self.assertIsNone(self.pipeline.post_policy_reason(post, later))

    def test_failed_former_occupancy_is_not_frozen_by_saved_sample_history(self):
        post = self.seed_post()
        later = NOW + timedelta(hours=2)
        new_sample = self.track(Reader(output([record(observed=later)])), later, "resample")
        self.assertTrue(new_sample["topics"][0]["history_match"])
        self.db.update_post(post["id"], later, status="failed")
        current = TRACK.load_cli_snapshot(self.db, self.cfg, later)
        self.assertFalse(current["topics"][0]["history_match"])
        self.assertEqual(len(TRACK.cli_report_to_news(current, self.cfg, later)[0]), 1)

    def test_another_ready_queued_sending_uncertain_or_published_record_blocks_event(self):
        own = self.seed_post()
        for status in ("ready", "queued", "sending", "uncertain", "published"):
            with self.subTest(status=status):
                other = self.seed_post("other-" + status, status, "other-" + status)
                self.assertIn("occupied", self.pipeline.post_policy_reason(own, NOW))
                self.db.update_post(other["id"], NOW, status="failed")
                self.assertIsNone(self.pipeline.post_policy_reason(own, NOW))

    def test_unavailable_snapshot_blocks_ready_submission_with_fixed_reason(self):
        post = self.seed_post()
        later = NOW + timedelta(minutes=5)
        self.fail_reader(later)
        self.assertIn("unavailable", self.pipeline.post_policy_reason(post, later))
        self.assertEqual(self.publisher.create_calls, 0)

    def test_changed_original_and_stale_cached_observation_fail_even_with_fresh_sample(self):
        post = self.seed_post()
        later = NOW + timedelta(hours=2)
        self.track(Reader(output([record(text=BODY + " 原帖新增了一句补充说明。", observed=later)])), later, "edited")
        self.assertIn("changed", self.pipeline.post_policy_reason(post, later))
        self.assertEqual(self.publisher.create_calls, 0)

    def test_read_failure_during_length_check_blocks_buffer_create(self):
        self.seed_post()
        self.db.set_paused(False, "local fixture only", NOW)
        later = NOW + timedelta(minutes=5)
        clock = {"now": NOW}
        self.pipeline.clock = lambda: clock["now"]
        def length_check(*args):
            self.fail_reader(later)
            clock["now"] = later
        self.publisher.ensure_platform_length = length_check
        with patch("xautoposter.pipeline.slots_between", return_value=[NOW + timedelta(minutes=30)]):
            stats = self.pipeline.run(NOW, "fake-producer")
        self.assertEqual(stats["submitted"], 0)
        self.assertEqual(self.publisher.create_calls, 0)
        self.assertEqual(len(self.db.posts(["expired"])), 1)
        self.assertEqual(self.db.paused()["paused"], 0)

    def test_rss_and_legacy_v1_evidence_never_invokes_new_snapshot_guard(self):
        rss = news_fixtures(NOW, count=1)[0]
        legacy = {**rss, "source_id": "x-public-snapshot", "x_context": {"observed_at": iso(NOW)}}
        self.cfg["x_tracking"]["backend"] = "official_api"
        with patch.object(TRACK, "load_cli_snapshot", side_effect=AssertionError("new backend guard")):
            self.assertIsNone(self.pipeline.agent_evidence_reason([rss, legacy], NOW))

    def test_changed_post_id_same_event_is_blocked_by_existing_occupancy(self):
        self.seed_post()
        later = NOW + timedelta(hours=2)
        sample = self.track(Reader(output([record("67890", "33333", "another", observed=later)]),
                                   output([record(observed=later)])), later, "new-author")
        self.assertTrue(sample["topics"][0]["history_match"])
        self.assertEqual(TRACK.cli_report_to_news(sample, self.cfg, later), ([], {}))


class PolicyCompatibilityTests(unittest.TestCase):
    def test_old_hash_exactly_matches_default_optional_upgrade(self):
        cfg = load()
        legacy = copy.deepcopy(cfg)
        legacy["sources"] = [src for src in legacy["sources"] if src["kind"] != "x_snapshot"]
        legacy["x_tracking"].pop("backend", None)
        legacy["x_tracking"].pop("agent_reach", None)
        db, collector, ai, publisher, http = (Mock() for _ in range(5))
        pipeline = Pipeline(cfg, db, collector, ai, publisher, http)
        expected = digest(json.dumps({**{key: legacy[key] for key in ("editorial", "collection", "sources")},
                                      "x_tracking": legacy.get("x_tracking"), "editorial_guard": POLICY_VERSION},
                                     sort_keys=True, ensure_ascii=False))
        expected_job = digest(json.dumps({**{key: legacy[key] for key in ("editorial", "collection", "ai", "sources")},
                                          "x_tracking": legacy.get("x_tracking"), "editorial_guard": POLICY_VERSION,
                                          "writing_version": WRITING_VERSION},
                                         sort_keys=True, ensure_ascii=False))
        self.assertEqual(pipeline.policy_hash(), expected)
        self.assertEqual(pipeline.content_config_hash(), expected_job)
        self.assertEqual(effective_policy_config(cfg), legacy)

    def test_effective_opt_in_invalidates_approval_but_inactive_reader_options_do_not(self):
        cfg = load()
        pipeline = Pipeline(cfg, *(Mock() for _ in range(5)))
        before = pipeline.policy_hash()
        original = copy.deepcopy(cfg)
        cfg["x_tracking"]["agent_reach"]["interval_minutes"] = 60
        self.assertEqual(pipeline.policy_hash(), before)
        cfg["x_tracking"].update(enabled=True, backend="agent_reach")
        self.assertNotEqual(pipeline.policy_hash(), before)
        agent_hash = pipeline.policy_hash()
        cfg["x_tracking"]["agent_reach"]["interval_minutes"] = 120
        self.assertNotEqual(pipeline.policy_hash(), agent_hash)
        self.assertEqual(original["x_tracking"]["agent_reach"]["interval_minutes"], 120)


if __name__ == "__main__":
    unittest.main()
