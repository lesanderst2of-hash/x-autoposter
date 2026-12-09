"""No paid generation for evidence that cannot survive actual free slots."""

import copy
import json
from datetime import timedelta
from unittest.mock import patch

from test_system import Base, NOW
from xautoposter.ai import BudgetExceeded
from xautoposter.demo import news_fixtures
from xautoposter.quality import eligible_clusters
from xautoposter.util import digest, iso
from xautoposter.x_trends import SOURCE_ID


class GenerationSlotTests(Base):
    def items(self, remaining=2, count=2, batch=0):
        items = news_fixtures(NOW, batch=batch, count=count)
        for item in items:
            item["published_at"] = iso(NOW - timedelta(hours=self.cfg["collection"]["max_age_hours"] - remaining))
        return items

    def collect_items(self, items):
        self.collector.collect = lambda now: copy.deepcopy(items)

    def test_real_run_skips_rank_when_every_candidate_expires_before_next_slot(self):
        self.collect_items(self.items())
        with patch("xautoposter.pipeline.slots_between", return_value=[NOW + timedelta(hours=3)]):
            result = self.pipeline.run(NOW)
        self.assertEqual(self.ai.calls, 0)
        self.assertEqual(result["generated"], 0)
        self.assertEqual(result["submitted"], 0)
        self.assertEqual(result["generation_slot_excluded_sources"], 2)
        self.assertEqual(self.db.rows("SELECT evaluated_at,used FROM news"),
                         [{"evaluated_at": None, "used": 0}] * 2)
        self.assertEqual(self.db.rows("SELECT * FROM content_jobs"), [])

    def test_equality_at_slot_is_not_sufficient_lifetime(self):
        self.collect_items(self.items(remaining=3, count=1))
        self.pipeline.generate(NOW, "equal", 1, {"generated": 0},
                               publication_slots=[NOW + timedelta(hours=3)])
        self.assertEqual(self.ai.calls, 0)

    def test_same_second_source_milliseconds_do_not_buy_an_unpublishable_slot(self):
        slot = NOW + timedelta(hours=3)
        item = self.items(remaining=3, count=1)[0]
        item["published_at"] = (slot - timedelta(hours=self.cfg["collection"]["max_age_hours"])
                                + timedelta(milliseconds=25)).isoformat()
        self.collect_items([item])
        self.assertEqual(self.pipeline.news_expiry(item), slot + timedelta(milliseconds=25))
        self.pipeline.generate(NOW, "fractional-expiry", 1, {"generated": 0}, publication_slots=[slot])
        self.assertEqual(self.ai.calls, 0)
        self.assertEqual(self.db.posts(["ready"]), [])
        self.assertIsNone(self.db.one("SELECT evaluated_at FROM news")["evaluated_at"])

    def test_next_whole_second_expiry_can_survive_the_slot(self):
        slot = NOW + timedelta(hours=3)
        item = self.items(remaining=3, count=1)[0]
        item["published_at"] = (slot - timedelta(hours=self.cfg["collection"]["max_age_hours"])
                                + timedelta(seconds=1)).isoformat()
        self.collect_items([item])
        self.pipeline.generate(NOW, "next-second-expiry", 1, {"generated": 0}, publication_slots=[slot])
        self.assertEqual(self.ai.calls, 3)
        self.assertEqual(self.db.posts(["ready"])[0]["expires_at"], iso(slot + timedelta(seconds=1)))

    def test_source_precision_fix_does_not_round_clock_or_weaken_future_slot_lead(self):
        self.collect_items(self.items(remaining=6, count=1))
        self.pipeline.clock = lambda: NOW + timedelta(milliseconds=25)
        slot = NOW + timedelta(minutes=self.cfg["schedule"]["lead_minutes"])
        self.pipeline.generate(NOW, "precise-lead", 1, {"generated": 0}, publication_slots=[slot])
        self.assertEqual(self.ai.calls, 0)

    def test_future_x_observation_keeps_full_precision_rejection(self):
        self.cfg["x_tracking"].update(enabled=True, backend="agent_reach")
        self.cfg["sources"] = [{"id": SOURCE_ID, "kind": "x_snapshot", "enabled": True, "backend": "agent_reach"}]
        observed = (NOW + timedelta(milliseconds=25)).isoformat()
        row = {"id": "12345", "created_at": iso(NOW - timedelta(minutes=1)),
               "observed_at": observed, "context_complete": True,
               "text": "Synthetic complete original", "author_id": "123", "author_handle": "fixture"}
        item = {**self.items(remaining=6, count=1)[0], "id": digest("https://x.com/i/web/status/12345"),
                "source_id": SOURCE_ID, "published_at": row["created_at"],
                "summary": "作者公开原帖，仅证明作者发言，不是独立事实核验。\n" + row["text"],
                "x_context": {"hotspot_topic_id": "fixture-topic", "scope_hash": "fixture-scope",
                              "created_at": row["created_at"], "observed_at": observed,
                              "author_id": row["author_id"], "author_handle": row["author_handle"]}}
        report = {"status": "sampled", "scope_hash": "fixture-scope", "records": [row],
                  "topics": [{"record_ids": [row["id"]], "history_match": False,
                              "eligible": True, "topic_id": "fixture-topic"}]}
        with patch("xautoposter.x_cli_tracking.load_cli_snapshot", return_value=report):
            self.assertEqual(self.pipeline.agent_evidence_reason([item], NOW), "Dated X evidence expired or invalid")

    def test_fresh_evidence_uses_existing_rank_compose_and_independent_audit(self):
        self.collect_items(self.items(remaining=6, count=1))
        stats = {"generated": 0}
        self.pipeline.generate(NOW, "viable", 1, stats, publication_slots=[NOW + timedelta(hours=3)])
        self.assertEqual(self.ai.calls, 3)
        self.assertEqual(stats["generated"], 1)
        self.assertEqual(len(self.db.posts(["ready"])), 1)
        self.assertEqual(self.buffer.create_calls, 0)

    def test_x_observation_lifetime_is_not_extended_to_reach_slot(self):
        item = self.items(remaining=12, count=1)[0]
        item["x_context"] = {"observed_at": iso(NOW)}
        self.assertEqual(self.pipeline.news_expiry(item), NOW + timedelta(hours=3))
        with patch.object(self.pipeline, "fresh_candidates", return_value=[item]), \
                patch.object(self.pipeline, "agent_evidence_reason", return_value=None):
            self.pipeline.generate(NOW, "x-expiring", 1, {"generated": 0},
                                   publication_slots=[NOW + timedelta(hours=4)])
        self.assertEqual(self.ai.calls, 0)

    def test_short_lived_x_does_not_crowd_out_long_lived_rss_before_input_fit(self):
        short, rss = self.items(remaining=12, batch=1)
        short.update(source_id=SOURCE_ID, primary_source=1)
        self.db.add_news([short, rss], NOW)
        self.cfg["collection"]["max_candidates"] = 1
        context = {short["id"]: {"score": 100, "watched_author": True,
                   "author_handle": "fixture", "author_id": "123",
                   "full_text": short["summary"], "created_at": short["published_at"],
                   "observed_at": iso(NOW)}}
        candidates = self.pipeline.fresh_candidates(NOW, context,
            publication_slots=[NOW + timedelta(hours=4)])
        self.assertEqual([item["id"] for item in candidates], [rss["id"]])
        self.assertIsNone(self.db.one("SELECT evaluated_at FROM news WHERE id=?", (short["id"],))["evaluated_at"])

    def seed_checkpoint(self, stage, items):
        self.db.add_news(items, NOW)
        clusters = eligible_clusters(self.ai.rank(items, [], NOW), items, self.cfg, [])
        payload = {"clusters": clusters}
        if stage == "drafted":
            payload["drafts"] = self.ai.compose(clusters, NOW)
        self.db.save_content_job("old-job", self.pipeline.content_config_hash(), stage, payload,
                                 min(self.pipeline.news_expiry(item) for item in items), NOW)
        old = self.db.one("SELECT * FROM content_jobs WHERE id='old-job'")
        self.ai.calls = 0
        return old

    def test_selected_and_drafted_checkpoints_keep_history_and_spend_nothing_when_slots_expire(self):
        for stage in ("selected", "drafted"):
            with self.subTest(stage=stage):
                self.db.execute("DELETE FROM content_jobs")
                items = self.items(batch=10 if stage == "selected" else 11)
                old = self.seed_checkpoint(stage, items)
                reserve = self.db.reserve_api("openai", stage, "fixture", 0.12, NOW)
                usage = self.db.one("SELECT * FROM api_usage WHERE id=?", (reserve,))
                self.collector.count = 0
                stats = {"generated": 0}
                self.pipeline.generate(NOW, "resume-" + stage, 2, stats,
                                       publication_slots=[NOW + timedelta(hours=3)])
                current = self.db.one("SELECT * FROM content_jobs WHERE id='old-job'")
                self.assertEqual(current["status"], "discarded")
                self.assertEqual(current["payload_json"], old["payload_json"])
                self.assertEqual(current["failures"], old["failures"])
                self.assertEqual(self.ai.calls, 0)
                self.assertEqual(self.db.one("SELECT * FROM api_usage WHERE id=?", (reserve,)), usage)
                self.assertEqual(stats["generation_slot_checkpoints_discarded"], 1)
                self.assertTrue(all(row["evaluated_at"] is None for row in self.db.rows("SELECT evaluated_at FROM news")))

    def test_only_one_draft_when_two_topics_can_survive_only_one_distinct_slot(self):
        self.collect_items(self.items(remaining=3))
        stats = {"generated": 0}
        with patch.object(self.ai, "compose", wraps=self.ai.compose) as compose:
            self.pipeline.generate(NOW, "one-slot", 2, stats,
                publication_slots=[NOW + timedelta(hours=2), NOW + timedelta(hours=4)])
        self.assertEqual(len(compose.call_args.args[0]), 1)
        self.assertEqual(stats["generated"], 1)
        self.assertEqual(stats["generation_slot_excluded_topics"], 1)
        self.assertEqual(sum(row["used"] for row in self.db.rows("SELECT used FROM news")), 1)

    def test_resumed_two_topic_checkpoint_is_not_rewritten_to_force_one_slot(self):
        old = self.seed_checkpoint("drafted", self.items(remaining=3))
        stats = {"generated": 0}
        self.pipeline.generate(NOW, "resume-one-slot", 2, stats,
            publication_slots=[NOW + timedelta(hours=2), NOW + timedelta(hours=4)])
        current = self.db.one("SELECT * FROM content_jobs WHERE id='old-job'")
        self.assertEqual(current["status"], "discarded")
        self.assertEqual(current["payload_json"], old["payload_json"])
        self.assertEqual(self.ai.calls, 0)

    def test_selected_checkpoint_uses_the_same_persisted_expiry_precision(self):
        slot = NOW + timedelta(hours=3)
        item = self.items(remaining=3, count=1)[0]
        item["published_at"] = (slot - timedelta(hours=self.cfg["collection"]["max_age_hours"])
                                + timedelta(milliseconds=25)).isoformat()
        old = self.seed_checkpoint("selected", [item])
        self.pipeline.generate(NOW, "fractional-resume", 1, {"generated": 0}, publication_slots=[slot])
        current = self.db.one("SELECT status,payload_json FROM content_jobs WHERE id='old-job'")
        self.assertEqual(current, {"status": "discarded", "payload_json": old["payload_json"]})
        self.assertEqual(self.ai.calls, 0)

    def test_collected_checkpoint_filters_into_new_job_without_overwriting_old_sources(self):
        short, long = self.items(remaining=2)
        long["published_at"] = self.items(remaining=6, count=1)[0]["published_at"]
        self.db.add_news([short, long], NOW)
        self.db.save_content_job("old-collected", self.pipeline.content_config_hash(), "collected",
                                 {"news": [short, long]}, NOW + timedelta(hours=2), NOW)
        old_payload = self.db.one("SELECT payload_json FROM content_jobs WHERE id='old-collected'")["payload_json"]
        self.collector.count = 0
        with patch.object(self.ai, "rank", wraps=self.ai.rank) as rank:
            self.pipeline.generate(NOW, "filtered-checkpoint", 1, {"generated": 0},
                                   publication_slots=[NOW + timedelta(hours=3)])
        self.assertEqual([item["id"] for item in rank.call_args.args[0]], [long["id"]])
        old = self.db.one("SELECT status,payload_json FROM content_jobs WHERE id='old-collected'")
        self.assertEqual(old, {"status": "discarded", "payload_json": old_payload})
        self.assertIsNone(self.db.one("SELECT evaluated_at FROM news WHERE id=?", (short["id"],))["evaluated_at"])

    def test_compose_wait_cannot_pay_for_audit_after_slot_lead_is_missed(self):
        self.collect_items(self.items(remaining=6, count=1))
        current, compose = [NOW], self.ai.compose
        self.pipeline.clock = lambda: current[0]
        def delayed(*args):
            drafts = compose(*args)
            current[0] = NOW + timedelta(hours=2)
            return drafts
        with patch.object(self.ai, "compose", side_effect=delayed), \
                patch.object(self.ai, "audit", wraps=self.ai.audit) as audit:
            self.pipeline.generate(NOW, "late-compose", 1, {"generated": 0},
                                   publication_slots=[NOW + timedelta(hours=2)])
        audit.assert_not_called()
        old = self.db.one("SELECT status,payload_json FROM content_jobs")
        self.assertEqual(old["status"], "discarded")
        self.assertTrue(json.loads(old["payload_json"])["drafts"])

    def test_rank_wait_cannot_pay_for_compose_after_slot_lead_is_missed(self):
        self.collect_items(self.items(remaining=6, count=1))
        current, rank = [NOW], self.ai.rank
        self.pipeline.clock = lambda: current[0]
        def delayed(*args):
            result = rank(*args)
            current[0] = NOW + timedelta(hours=2)
            return result
        with patch.object(self.ai, "rank", side_effect=delayed), \
                patch.object(self.ai, "compose", wraps=self.ai.compose) as compose:
            self.pipeline.generate(NOW, "late-rank", 1, {"generated": 0},
                                   publication_slots=[NOW + timedelta(hours=2)])
        compose.assert_not_called()
        self.assertTrue(all(row["evaluated_at"] is None for row in self.db.rows("SELECT evaluated_at FROM news")))

    def test_missing_first_reserved_slot_does_not_repack_paid_work_into_later_slots(self):
        self.collect_items(self.items(remaining=8))
        current, rank = [NOW], self.ai.rank
        self.pipeline.clock = lambda: current[0]
        def delayed(*args):
            result = rank(*args)
            current[0] = NOW + timedelta(hours=2)
            return result
        with patch.object(self.ai, "rank", side_effect=delayed), \
                patch.object(self.ai, "compose", wraps=self.ai.compose) as compose:
            self.pipeline.generate(NOW, "frozen-slot-order", 2, {"generated": 0},
                publication_slots=[NOW + timedelta(hours=2), NOW + timedelta(hours=4)])
        compose.assert_not_called()
        self.assertEqual(self.db.posts(["ready"]), [])

    def test_existing_ready_occupies_first_slot_without_losing_its_content_or_queue(self):
        old = self.seed(100)
        self.collect_items(self.items(remaining=2, count=1))
        slots = [NOW + timedelta(hours=1), NOW + timedelta(hours=3)]
        with patch("xautoposter.pipeline.slots_between", return_value=slots):
            result = self.pipeline.run(NOW)
        self.assertEqual(self.ai.calls, 0)
        self.assertEqual(result["submitted"], 1)
        saved = self.db.posts(["queued"])[0]
        self.assertEqual(saved["id"], old["id"])
        self.assertEqual(saved["text"], old["text"])
        # Ordinary submission pins its wire intent; original approval/source
        # fields remain intact, rather than being rewritten by the slot filter.
        evidence = json.loads(saved["evidence_json"])
        self.assertTrue(all(evidence[key] == value for key, value in json.loads(old["evidence_json"]).items()))
        self.assertEqual(saved["due_at"], iso(slots[0]))

    def test_old_generate_override_signature_and_exception_cleanup_remain_compatible(self):
        seen = []
        def override(now, run_id, limit, stats):
            seen.append(self.pipeline._generation_slots)
            raise BudgetExceeded()
        with patch.object(self.pipeline, "generate", side_effect=override):
            self.pipeline.run(NOW)
        self.assertTrue(seen[0])
        self.assertIsNone(self.pipeline._generation_slots)
        self.collect_items(self.items(remaining=2, count=1))
        self.pipeline.generate(NOW, "direct-compatibility", 1, {"generated": 0})
        self.assertEqual(self.ai.calls, 3)
