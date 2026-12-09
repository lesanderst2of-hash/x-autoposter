import copy
import json
import os
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta
from unittest.mock import patch

from xautoposter.ai import AUDIT, BudgetExceeded, OpenAI, validate_schema
from xautoposter.buffer import AmbiguousDelivery, Buffer, QueueFull
from xautoposter.collectors import Collector, parse_rss, validate_url
from xautoposter.config import load, validate
from xautoposter.database import Database
from xautoposter.demo import FixtureAI, FixtureBuffer, FixtureCollector, news_fixtures
from xautoposter.models import select_model
from xautoposter.pipeline import Pipeline
from xautoposter.quality import draft_check, eligible_clusters, review_passes
from xautoposter.scheduling import counts_by_day, slots_between
from xautoposter.transport import HTTP, RemoteError
from xautoposter.util import (
    UTC,
    canonical_url,
    digest,
    iso,
    normalize,
    parse_date,
    weighted_length,
)

NOW = datetime(2026, 10, 11, 0, 17, tzinfo=UTC)


class NoNetwork:
    offline = True

    def json(self, *a, **k):
        raise AssertionError("Offline test attempted network")


class StubHTTP:
    def __init__(self, responses):
        self.responses, self.calls = iter(responses), []

    def json(self, url, **kw):
        self.calls.append((url, kw))
        r = next(self.responses)
        if isinstance(r, Exception):
            raise r
        return r, {}


class Base(unittest.TestCase):
    # Only explicit business fixtures opt in; restart/durability tests keep Database.
    database_factory = None

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = (self.database_factory or Database)(
            "sqlite:///" + self.temp.name + "/db.sqlite", initialize=True)
        self.db.set_paused(False, "test", NOW)
        self.cfg = load()
        # Fixture suite keeps its original capacity and synthetic source isolation.
        self.cfg["ai"]["budget_limits_enabled"] = True
        self.cfg["schedule"].update(mode="fixed", lookahead_hours=6)
        self.cfg["schedule"]["daily_target"] = 20
        self.cfg["sources"] = []
        self.ai, self.buffer, self.collector = (
            FixtureAI(),
            FixtureBuffer(),
            FixtureCollector(),
        )
        self.pipeline = Pipeline(
            self.cfg, self.db, self.collector, self.ai, self.buffer, NoNetwork()
        )

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def seed(self, i, now=NOW):
        key, text = (
            "fixture-event-" + str(i),
            "Synthetic queued record " + str(i) + " " + str(uuid.uuid4()),
        )
        p = dict(
            id=str(uuid.uuid4()),
            topic_id=digest(key),
            topic_label=key,
            text=text,
            text_hash=digest(normalize(text)),
            evidence_json='{"policy_hash":"' + self.pipeline.policy_hash() + '"}',
            quality_score=95,
            value_score=90,
            generated_at=iso(now),
            expires_at=iso(now + timedelta(hours=18)),
            status="ready",
            run_id="fixture",
            updated_at=iso(now),
            news_ids=[],
        )
        self.assertTrue(self.db.add_post(p, now))
        return p


class PipelineTests(Base):
    def test_complete_batch(self):
        r = self.pipeline.run(NOW)
        self.assertEqual(r["submitted"], 5)
        self.assertEqual(self.ai.calls, 3)
        self.assertEqual(len(self.db.posts(["queued"])), 5)

    def test_editorial_funnel_success_counts_are_observable(self):
        result = self.pipeline.run(NOW)
        self.assertEqual(result["editorial_outcome"], "generated")
        self.assertEqual(result["ranked_topics"], 5)
        self.assertEqual(result["selected_topics"], 5)
        self.assertEqual(result["drafts_returned"], 5)
        self.assertEqual(result["drafts_accepted"], 5)
        self.assertEqual(result["reviews_returned"], 5)
        self.assertEqual(result["audit_approved"], 5)
        self.assertNotIn("audit_rejection_reasons", result)

    def test_below_threshold_audit_reports_code_not_private_reason(self):
        original = self.ai.audit

        def low_quality(posts, recent, now):
            return [{**r, "quality_score": self.cfg["editorial"]["min_quality_score"] - 1,
                     "reason": "fixture-private-audit-prose"}
                    for r in original(posts, recent, now)]

        self.ai.audit = low_quality
        result = self.pipeline.run(NOW)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["selected_topics"], 5)
        self.assertEqual(result["generated"], 0)
        self.assertEqual(result["submitted"], 0)
        self.assertEqual(result["editorial_outcome"], "audit_rejected")
        self.assertEqual(result["drafts_accepted"], 5)
        self.assertEqual(result["audit_approved"], 0)
        self.assertEqual(result["audit_rejection_reasons"],
                         {"quality_below_threshold": 5})
        self.assertNotIn("fixture-private-audit-prose", json.dumps(result))
        self.assertEqual(len(self.db.posts(["ready"])), 0)

    def test_omitted_drafts_have_distinct_outcome(self):
        self.ai.compose = lambda *args: []
        result = self.pipeline.run(NOW)
        self.assertEqual(result["selected_topics"], 5)
        self.assertEqual(result["drafts_returned"], 0)
        self.assertEqual(result["drafts_accepted"], 0)
        self.assertEqual(result["editorial_outcome"], "no_drafts_returned")
        self.assertEqual(result["generated"], 0)

    def test_draft_rejection_codes_are_counted_without_publish(self):
        original = self.ai.compose

        def empty_bodies(*args):
            return [{**draft, "body": ""} for draft in original(*args)]

        self.ai.compose = empty_bodies
        result = self.pipeline.run(NOW)
        self.assertEqual(result["editorial_outcome"], "draft_checks_rejected")
        self.assertEqual(result["drafts_returned"], 5)
        self.assertEqual(result["drafts_accepted"], 0)
        self.assertEqual(result["draft_rejection_reasons"],
                         {"links_mentions_or_empty": 5})
        self.assertEqual(result["submitted"], 0)

    def test_dry_run_no_buffer(self):
        self.buffer.snapshot = self.buffer.create = lambda *a: self.fail("dry-run contacted Buffer")
        r = self.pipeline.run(NOW, dry_run=True)
        self.assertEqual(r["submitted"], 0)
        self.assertEqual(len(r["preview"]), 5)

    def test_duplicate_task(self):
        self.pipeline.run(NOW, run_id="first")
        calls = self.ai.calls
        r = self.pipeline.run(NOW + timedelta(minutes=5), run_id="second")
        self.assertEqual(r["status"], "duplicate_task_skipped")
        self.assertEqual(self.ai.calls, calls)
        self.assertEqual(self.buffer.create_calls, 5)

    def test_same_workflow_id_rerun(self):
        self.pipeline.run(NOW, run_id="same")
        self.assertEqual(
            self.pipeline.run(NOW + timedelta(hours=6), run_id="same")["status"],
            "duplicate_task_skipped",
        )

    def test_timeout_accepted_reconciled_without_resend(self):
        self.buffer.mode = "timeout_accepted"
        self.assertEqual(self.pipeline.run(NOW)["status"], "paused")
        self.assertEqual(len(self.db.posts(["uncertain"])), 1)
        self.buffer.mode = "ok"
        self.pipeline.run(NOW + timedelta(minutes=3))
        self.assertEqual(len(self.db.posts(["uncertain"])), 0)
        self.assertEqual(len(self.db.posts(["queued"])), 1)
        self.assertEqual(self.buffer.create_calls, 1)
        self.assertTrue(self.db.paused()["paused"])

    def test_timeout_absent_never_auto_resends(self):
        self.buffer.mode = "timeout_absent"
        self.pipeline.run(NOW)
        for h in (6, 12):
            self.db.set_paused(False, "attempted resume", NOW)
            self.pipeline.run(NOW + timedelta(hours=h))
        self.assertEqual(self.buffer.create_calls, 1)
        self.assertEqual(len(self.db.posts(["uncertain"])), 1)
        self.assertTrue(self.db.paused()["paused"])

    def test_crash_after_remote_success(self):
        original = self.db.update_post
        once = [True]

        def broken(id, now, **fields):
            if fields.get("status") == "queued" and once[0]:
                once[0] = False
                raise RuntimeError("simulated crash after acceptance")
            return original(id, now, **fields)

        self.db.update_post = broken
        with self.assertRaises(RuntimeError):
            self.pipeline.run(NOW)
        self.assertEqual(len(self.db.posts(["sending"])), 1)
        self.pipeline.run(NOW + timedelta(minutes=5))
        self.assertEqual(len(self.db.posts(["queued"])), 1)
        self.assertEqual(self.buffer.create_calls, 1)

    def test_queue_full_returns_ready_and_recovers(self):
        self.buffer.mode = "full"
        self.assertEqual(self.pipeline.run(NOW)["status"], "capacity_or_budget_limited")
        self.assertEqual(len(self.db.posts(["ready"])), 5)
        self.assertFalse(self.db.paused()["paused"])
        self.buffer.mode = "ok"
        self.assertEqual(self.pipeline.run(NOW + timedelta(hours=6))["submitted"], 5)

    def fill_remote(self, n):
        self.buffer.remote = [
            dict(
                id=str(i),
                text="external",
                status="scheduled",
                dueAt=iso(NOW + timedelta(hours=10)),
                createdAt=iso(NOW),
                sentAt=None,
            )
            for i in range(n)
        ]

    def test_full_queue_no_ai(self):
        self.fill_remote(10)
        self.assertEqual(self.pipeline.run(NOW)["submitted"], 0)
        self.assertEqual(self.ai.calls, 0)

    def test_external_posts_consume_capacity(self):
        self.fill_remote(8)
        self.assertEqual(self.pipeline.run(NOW)["submitted"], 2)
        self.assertEqual(len(self.buffer.remote), 10)

    def test_published_reconciliation_and_daily_count(self):
        self.pipeline.run(NOW)
        self.db.set_paused(True, "pause", NOW)
        self.pipeline.run(NOW + timedelta(hours=6))
        self.assertEqual(len(self.db.posts(["published"])), 5)
        self.assertEqual(counts_by_day(self.db, [], self.cfg)["2026-10-11"], 5)

    def test_missing_remote_halts(self):
        self.pipeline.run(NOW)
        self.buffer.remote.clear()
        self.assertEqual(self.pipeline.run(NOW + timedelta(hours=6))["status"], "paused")
        self.assertEqual(self.buffer.create_calls, 5)

    def test_remote_error_status_halts(self):
        self.pipeline.run(NOW)
        self.buffer.remote[0]["status"] = "error"
        self.pipeline.run(NOW + timedelta(minutes=2))
        self.assertTrue(self.db.paused()["paused"])
        self.assertEqual(len(self.db.posts(["failed"])), 1)

    def test_runtime_gate(self):
        self.assertEqual(self.pipeline.run(NOW, enabled=False)["status"], "runtime_gate_disabled")
        self.assertEqual(self.ai.calls, 0)
        self.assertEqual(self.buffer.create_calls, 0)

    def test_paused_buffer(self):
        self.buffer.paused = True
        self.assertEqual(self.pipeline.run(NOW)["status"], "paused")
        self.assertEqual(self.ai.calls, 0)

    def test_empty_news_valid(self):
        self.collector.count = 0
        r = self.pipeline.run(NOW)
        self.assertEqual(r["status"], "complete")
        self.assertEqual(r["generated"], 0)

    def test_ai_budget_still_publishes_existing_ready(self):
        self.seed(100)

        def exhausted(*a):
            raise BudgetExceeded()

        self.ai.rank = exhausted
        r = self.pipeline.run(NOW)
        self.assertEqual(r["submitted"], 1)
        self.assertTrue(r["ai_budget_limited"])

    def test_twenty_posts_four_refills(self):
        self.collector.count = 0
        first = NOW.replace(hour=16) - timedelta(days=1)
        maximum = 0
        for batch in range(4):
            t = first + timedelta(hours=6 * batch)
            for i in range(5):
                self.seed(batch * 5 + i, t)
            self.assertEqual(self.pipeline.run(t)["submitted"], 5)
            maximum = max(
                maximum,
                len([p for p in self.buffer.remote if p["status"] == "scheduled"]),
            )
        self.assertEqual(self.buffer.create_calls, 20)
        self.assertLessEqual(maximum, 10)
        self.assertEqual(counts_by_day(self.db, [], self.cfg)["2026-10-11"], 20)

    def test_daily_target(self):
        self.cfg["schedule"]["daily_target"] = 3
        self.assertEqual(self.pipeline.run(NOW)["submitted"], 3)

    def test_expired_ready(self):
        self.collector.count = 0
        self.seed(100, NOW - timedelta(days=2))
        self.pipeline.run(NOW)
        self.assertEqual(len(self.db.posts(["expired"])), 1)
        self.assertEqual(self.buffer.create_calls, 0)

    def test_concurrent_worker_lock(self):
        second = Database(self.db.url)
        try:
            with self.db.lock() as a:
                self.assertTrue(a)
                with second.lock() as b:
                    self.assertFalse(b)
        finally:
            second.close()

    def test_history_persists(self):
        self.db.add_news(news_fixtures(NOW), NOW)
        second = Database(self.db.url)
        try:
            self.assertEqual(len(second.fresh_news(NOW - timedelta(hours=2), 10)), 5)
        finally:
            second.close()

    def test_unique_topic_and_text(self):
        p = self.seed(1)
        p["id"] = str(uuid.uuid4())
        self.assertFalse(self.db.add_post(p, NOW))
        self.assertEqual(len(self.db.posts(["ready"])), 1)

    def test_transient_read_defers(self):
        def down(*a):
            raise RemoteError("temporary", 503)

        self.buffer.snapshot = down
        self.assertEqual(self.pipeline.run(NOW)["status"], "deferred")
        self.assertFalse(self.db.paused()["paused"])
        self.assertEqual(self.buffer.create_calls, 0)

    def test_late_generation_skips_missed_slot(self):
        self.pipeline.clock = lambda: NOW + timedelta(hours=2)
        r = self.pipeline.run(NOW)
        self.assertGreater(r["missed_slots"], 0)
        self.assertLess(r["submitted"], 5)
        for remote in self.buffer.remote:
            self.assertGreater(parse_date(remote["dueAt"]), NOW + timedelta(hours=2))

    def test_used_title_dedup_across_sources(self):
        items = news_fixtures(NOW, count=1)
        self.db.add_news(items, NOW)
        self.db.execute("UPDATE news SET used=1 WHERE id=?", (items[0]["id"],))
        duplicate = {
            **items[0],
            "id": "another-source-id",
            "url": "https://fixture.example/duplicate",
        }
        self.db.add_news([duplicate], NOW)
        self.assertEqual(self.db.fresh_news(NOW - timedelta(hours=1), 10), [])

    def test_zero_provider_daily_limit_stops_submission(self):
        self.buffer.daily_limits = lambda *a: {
            "limit": 0,
            "isAtLimit": False,
            "scheduled": 0,
            "sent": 0,
        }
        self.assertEqual(self.pipeline.run(NOW)["submitted"], 0)


class QualityTests(Base):
    def setUp(self):
        super().setUp()
        self.news = news_fixtures(NOW)
        self.clusters = eligible_clusters(self.ai.rank(self.news, [], NOW), self.news, self.cfg, [])
        self.draft = self.ai.compose(self.clusters, NOW)[0]

    def check(self):
        return draft_check(self.draft, self.clusters[0], self.cfg, [])

    def test_invented_quote(self):
        self.draft["claims"][0]["quote"] = "invented evidence statement"
        self.assertEqual(self.check()[1], "invalid_source_or_quote")

    def test_unknown_source(self):
        self.draft["claims"][0]["source_id"] = "missing"
        self.assertIsNone(self.check()[0])

    def test_unsupported_number(self):
        self.draft["body"] += " Revenue rose 999 percent."
        self.assertEqual(self.check()[1], "unsupported_number")

    def test_untrusted_links_and_mentions(self):
        for addon in (" @someone", " https://evil.example"):
            d = copy.deepcopy(self.draft)
            d["body"] += addon
            self.assertIsNone(draft_check(d, self.clusters[0], self.cfg, [])[0])

    def test_cjk_overlength(self):
        self.cfg["editorial"]["max_weighted_length"] = 280
        self.draft["body"] = "新闻" * 100
        self.assertEqual(self.check()[1], "overlength")

    def test_unsafe_unsupported_duplicate_reviews(self):
        r = dict(
            quality_score=100,
            all_facts_supported=True,
            safe=True,
            original=True,
            relevant=True,
            duplicate=False,
            style_issue="none",
        )
        for k in ("all_facts_supported", "safe", "original", "relevant"):
            self.assertFalse(review_passes({**r, k: False}, self.cfg))
        self.assertFalse(review_passes({**r, "duplicate": True}, self.cfg))
        self.assertFalse(review_passes(None, self.cfg))

    def test_lowered_threshold_keeps_all_review_flags_required(self):
        minimum = self.cfg["editorial"]["min_quality_score"]
        review = dict(quality_score=minimum, all_facts_supported=True, safe=True,
                      original=True, relevant=True, duplicate=False, style_issue="none")
        for score in (minimum, minimum + 1, 100):
            self.assertTrue(review_passes({**review, "quality_score": score}, self.cfg))
        self.assertFalse(review_passes({**review, "quality_score": minimum - 1}, self.cfg))
        for flag in ("all_facts_supported", "safe", "original", "relevant"):
            with self.subTest(flag=flag):
                self.assertFalse(review_passes({**review, flag: False}, self.cfg))
        self.assertFalse(review_passes({**review, "duplicate": True}, self.cfg))

    def test_short_cited_primary_excerpt_has_explicit_attribution_and_original_link(self):
        source = self.clusters[0]["news"][0]
        self.draft["body"] = source["summary"]
        checked, reason = self.check()
        self.assertIsNone(reason)
        self.assertEqual(checked["body"], source["summary"])
        self.assertEqual(checked["text"], "原文摘录（来源见链接）：\n" + source["summary"] + "\n" + source["url"])
        self.assertEqual(checked["claims"], self.draft["claims"])

    def test_copied_source_needs_explicit_repost_permission_and_public_link(self):
        self.draft["body"] = self.clusters[0]["news"][0]["summary"]
        for fields in ({"allow_attributed_reposts": False}, {"include_source_url": False}):
            cfg = copy.deepcopy(self.cfg)
            cfg["editorial"].update(fields)
            self.assertEqual(draft_check(self.draft, self.clusters[0], cfg, [])[1], "verbatim_source")
        self.cfg["editorial"].pop("allow_attributed_reposts")
        self.assertEqual(self.check()[1], "verbatim_source")

    def test_excerpt_must_be_from_the_cited_primary_not_other_cluster_evidence(self):
        source = self.clusters[0]["news"][0]
        self.draft["body"] = source["summary"]
        source["primary_source"] = 0
        self.assertEqual(self.check()[1], "verbatim_source")
        source["primary_source"] = 1
        extra = self.news[1]
        self.clusters[0]["news"].append(extra)
        self.draft["body"] = extra["summary"]
        self.assertEqual(self.check()[1], "verbatim_source")

    def test_long_source_copy_and_normalized_near_copy_do_not_get_excerpt_permission(self):
        source = self.clusters[0]["news"][0]
        self.draft["body"] = source["summary"].upper()
        self.assertEqual(self.check()[1], "verbatim_source")
        source["summary"] = "公开原文保持必要背景和上下文。" * 30
        self.draft["body"] = source["summary"]
        self.draft["claims"] = [{"statement": source["summary"], "source_id": source["id"],
                                 "quote": source["summary"][:30]}]
        self.assertGreater(len(self.draft["body"]), 280)
        self.assertEqual(self.check()[1], "verbatim_source")

    def test_excerpt_attribution_counts_toward_an_explicit_operator_length_cap(self):
        source = self.clusters[0]["news"][0]
        self.draft["body"] = source["summary"]
        self.cfg["editorial"]["max_weighted_length"] = weighted_length(source["summary"] + "\n" + source["url"])
        self.assertEqual(self.check()[1], "overlength")

    def test_short_excerpts_deduplicate_the_words_not_the_common_attribution_label(self):
        source = self.clusters[0]["news"][0]
        source["summary"] = self.draft["body"] = "abcdefgh"
        self.draft["claims"] = [{"statement": "abcdefgh", "source_id": source["id"], "quote": "abcdefgh"}]
        first, reason = self.check()
        self.assertIsNone(reason)
        self.assertEqual(draft_check(self.draft, self.clusters[0], self.cfg, [{"text": first["text"]}])[1], "text_duplicate")
        source["summary"] = self.draft["body"] = "qrstuvwx"
        self.draft["claims"][0].update(statement="qrstuvwx", quote="qrstuvwx")
        self.assertIsNone(draft_check(self.draft, self.clusters[0], self.cfg, [{"text": first["text"]}])[1])

    def test_source_repost_still_requires_valid_evidence_and_supported_numbers(self):
        self.draft["body"] = self.clusters[0]["news"][0]["summary"]
        self.draft["claims"][0]["quote"] = "invented evidence statement"
        self.assertEqual(self.check()[1], "invalid_source_or_quote")
        self.draft["claims"][0]["quote"] = self.draft["body"]
        self.draft["body"] += " 999"
        self.assertEqual(self.check()[1], "unsupported_number")

    def test_independent_publishers_and_cluster_dedup(self):
        news = news_fixtures(NOW, count=2)
        for n in news:
            n["primary_source"] = 0
            n["publisher"] = n["id"]
        cluster = dict(
            key="same-event",
            label="same",
            news_ids=[n["id"] for n in news],
            value_score=90,
            relevant=True,
            timely=True,
            reliable=True,
        )
        self.assertEqual(len(eligible_clusters([cluster], news, self.cfg, [])), 1)
        news[1]["publisher"] = news[0]["publisher"]
        self.assertEqual(len(eligible_clusters([cluster], news, self.cfg, [])), 0)

    def test_invented_rank_ids(self):
        r = self.ai.rank(self.news, [], NOW)
        r[0]["news_ids"] = ["invented"]
        self.assertEqual(len(eligible_clusters(r[:1], self.news, self.cfg, [])), 0)

    def test_invalid_structured_output(self):
        with self.assertRaises(ValueError):
            validate_schema({"reviews": [{"key": "x"}]}, AUDIT)

    def test_overlapping_cluster_sources_cannot_double_post(self):
        ranked = self.ai.rank(self.news, [], NOW)
        duplicate = {**ranked[0], "key": "same-source-new-key"}
        selected = eligible_clusters([ranked[0], duplicate], self.news, self.cfg, [])
        self.assertEqual(len(selected), 1)


class CollectorTests(Base):
    def test_json_single_item_accepts_only_explicit_objects_and_retains_mapping(self):
        src = dict(id="public-json", kind="json", enabled=True, url="https://example.org/api",
                   allowed_domains=["example.org"], trust=0.9, primary=True,
                   fields={"title": "name", "url": "html_url", "summary": "body", "published_at": "merged_at"})
        item = dict(name="Merged change", html_url="https://example.org/change", merged_at=iso(NOW),
                    body="A specific source-provided description of the merged change.")
        expected = [{name: item[field] for name, field in src["fields"].items()}]
        for options, response in (({"single_item": True}, item),
                                  ({"single_item": True, "items_path": "payload"}, {"payload": item}),
                                  ({}, [item]), ({"single_item": False}, [item])):
            with self.subTest(options=options):
                http = StubHTTP([response])
                self.assertEqual(Collector(http, self.cfg).json_api({**src, **options}), expected)
                self.assertEqual(http.calls[0][1], {"headers": {}, "safe_read": True, "attempts": 2})

    def test_json_single_item_and_array_mode_reject_incorrect_shapes(self):
        src = dict(id="public-json", url="https://example.org/api", fields={})
        for options, response in (({"single_item": True}, []), ({"single_item": True}, None),
                                  ({"single_item": True}, "text"), ({"single_item": True}, 1),
                                  ({}, {}), ({"single_item": False}, {})):
            with self.subTest(options=options, response=response), self.assertRaises(ValueError):
                Collector(StubHTTP([response]), self.cfg).json_api({**src, **options})

    def test_json_single_item_flag_rejects_non_boolean_before_request_and_in_config(self):
        src = dict(id="public-json", kind="json", enabled=True, url="https://example.org/api",
                   allowed_domains=["example.org"], trust=0.9, primary=True,
                   fields={name: name for name in ("title", "url", "summary", "published_at")})
        for flag in ("true", 0, 1, None):
            with self.subTest(single_item=flag):
                self.cfg["sources"] = [{**src, "single_item": flag}]
                with self.assertRaises(ValueError):
                    validate(self.cfg)
                with self.assertRaises(ValueError):
                    Collector(NoNetwork(), self.cfg).json_api(self.cfg["sources"][0])

    def test_release_metadata_boolean_is_prefixed_before_summary_truncation(self):
        collector = Collector(NoNetwork(), self.cfg)
        self.cfg["collection"]["max_source_chars"] = 60
        src = dict(id="s", allowed_domains=["example.org"], trust=0.9, primary=True)
        item = dict(url="https://example.org/release", title="Release", published_at=iso(NOW),
                    summary="A specific source-provided description of this release. " * 4)
        for flag, prefix in ((True, "官方发布元数据：预发布构建。"),
                             (False, "官方发布元数据：非预发布构建。")):
            with self.subTest(prerelease=flag):
                news = collector.convert(src, {**item, "prerelease": flag}, NOW)
                self.assertEqual(news.summary, (prefix + item["summary"])[:60])
        self.assertEqual(collector.convert(src, item, NOW).summary, item["summary"][:60])

    def test_release_metadata_requires_boolean_and_does_not_pad_short_evidence(self):
        collector = Collector(NoNetwork(), self.cfg)
        src = dict(id="s", allowed_domains=["example.org"], trust=0.9, primary=True)
        item = dict(url="https://example.org/release", title="Release", published_at=iso(NOW),
                    summary="A specific source-provided description of this release.")
        for flag in ("false", 0, 1, None):
            with self.subTest(prerelease=flag):
                news, reason = collector.convert_with_reason(src, {**item, "prerelease": flag}, NOW)
                self.assertIsNone(news)
                self.assertEqual(reason, "invalid_release_metadata")
        news, reason = collector.convert_with_reason(src, {**item, "summary": "Too little source detail.",
                                                          "prerelease": True}, NOW)
        self.assertIsNone(news)
        self.assertEqual(reason, "insufficient_summary")

    def test_rss_and_atom(self):
        rss = b"<rss><channel><item><title>Title</title><link>https://example.org/x</link><pubDate>Sun, 11 Oct 2026 00:00:00 GMT</pubDate><description>Useful source summary.</description></item></channel></rss>"
        self.assertEqual(parse_rss(rss)[0]["title"], "Title")
        atom = b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Atom</title><link href="https://example.org/a"/><published>2026-10-11T00:00:00Z</published><summary>Source summary.</summary></entry></feed>'
        self.assertEqual(parse_rss(atom)[0]["url"], "https://example.org/a")

    def test_xml_entities_blocked(self):
        with self.assertRaises(ValueError):
            parse_rss(b'<!DOCTYPE foo [<!ENTITY a "x">]><rss/>')

    def test_missing_stale_future_dates(self):
        c = Collector(NoNetwork(), self.cfg)
        src = dict(id="s", allowed_domains=["example.org"], trust=0.9, primary=True)
        item = dict(
            url="https://example.org/x",
            title="Title",
            summary="A useful long description of a specific new factual event.",
        )
        for dt in (None, iso(NOW - timedelta(days=2)), iso(NOW + timedelta(hours=1))):
            item["published_at"] = dt
            self.assertIsNone(c.convert(src, item, NOW))
        item["published_at"] = iso(NOW)
        self.assertIsNotNone(c.convert(src, item, NOW))

    def test_private_hosts_and_credentials_blocked(self):
        for u in (
            "http://example.org",
            "https://user:password@example.org",
            "https://evil.org",
            "https://example.org:8080",
        ):
            with self.assertRaises(ValueError):
                validate_url(u, ["example.org"], resolve=False)
        with (
            patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("127.0.0.1", 443))]),
            self.assertRaises(ValueError),
        ):
            validate_url("https://example.org", ["example.org"])

    def test_failed_source_isolated(self):
        self.cfg["sources"] = [
            dict(
                id=id,
                enabled=True,
                kind="fake",
                url="https://example.org/rss",
                allowed_domains=["example.org"],
                trust=0.9,
            )
            for id in ("broken", "good")
        ]
        c = Collector(NoNetwork(), self.cfg)

        def handler(src):
            if src["id"] == "broken":
                raise RemoteError("down")
            return [
                dict(
                    url="https://example.org/item",
                    title="Title",
                    published_at=iso(NOW),
                    summary="A useful long description of a specific new factual event.",
                )
            ]

        c.register("fake", handler)
        with patch("xautoposter.collectors.validate_url"):
            self.assertEqual(len(c.collect(NOW)), 1)
        self.assertEqual(len(c.errors), 1)

    def test_canonical_url_and_naive_date(self):
        self.assertEqual(
            canonical_url("https://example.org/a?utm_source=rss#x"),
            "https://example.org/a",
        )
        self.assertIsNone(parse_date("2026-10-11T00:00:00"))


class ProviderTests(Base):
    def client(self, responses):
        self.http = StubHTTP(responses)
        return Buffer("secret", "org", "chan", self.http, self.db, self.cfg)

    def test_500_mutation_no_retry(self):
        b = self.client([RemoteError("server", 503)])
        with self.assertRaises(AmbiguousDelivery):
            b.create({"text": "post"}, NOW, NOW)
        self.assertEqual(len(self.http.calls), 1)

    def test_graphql_error_ambiguous(self):
        b = self.client(
            [{"errors": [{"message": "resolver failed"}], "data": {"createPost": None}}]
        )
        with self.assertRaises(AmbiguousDelivery):
            b.create({"text": "post"}, NOW, NOW)

    def test_typed_queue_rejection(self):
        b = self.client(
            [
                {
                    "data": {
                        "createPost": {
                            "__typename": "LimitReachedError",
                            "message": "full",
                        }
                    }
                }
            ]
        )
        with self.assertRaises(QueueFull):
            b.create({"text": "post"}, NOW, NOW)

    def test_429_cooldown_persistent(self):
        b = self.client([RemoteError("limited", 429, 7200)])
        with self.assertRaises(BudgetExceeded):
            b.create({"text": "post"}, NOW, NOW)
        self.assertTrue(self.db.cooldown("buffer", NOW + timedelta(hours=1)))
        with self.assertRaises(BudgetExceeded):
            b.query("query{}", {}, NOW + timedelta(minutes=1))
        self.assertEqual(len(self.http.calls), 1)

    def test_shorter_cooldown_does_not_override_longer_limit(self):
        self.db.defer("buffer", NOW, 7200)
        self.db.defer("buffer", NOW, 60)
        self.assertTrue(self.db.cooldown("buffer", NOW + timedelta(hours=1)))

    def test_single_post_query_has_only_documented_input(self):
        b = self.client([{"data": {"post": {"id": "post-id"}}}])
        self.assertEqual(b.get_post("post-id", NOW)["id"], "post-id")
        self.assertEqual(
            self.http.calls[0][1]["payload"]["variables"], {"input": {"id": "post-id"}}
        )

    def test_truncated_pagination_fails_closed(self):
        self.cfg["buffer"]["max_pages"] = 1
        b = self.client(
            [
                {
                    "data": {
                        "posts": {
                            "edges": [],
                            "pageInfo": {"hasNextPage": True, "endCursor": "next"},
                        }
                    }
                }
            ]
        )
        with self.assertRaises(RemoteError):
            b.list_posts({}, NOW)

    def test_official_success_payload(self):
        b = self.client(
            [
                {
                    "data": {
                        "createPost": {
                            "__typename": "PostActionSuccess",
                            "post": {
                                "id": "id",
                                "channelId": "chan",
                                "text": "post",
                                "dueAt": iso(NOW),
                                "status": "scheduled",
                            },
                        }
                    }
                }
            ]
        )
        self.assertEqual(b.create({"text": "post"}, NOW, NOW)["id"], "id")
        kw = self.http.calls[0][1]
        inp = kw["payload"]["variables"]["input"]
        self.assertEqual(inp["mode"], "customScheduled")
        self.assertEqual(inp["assets"], [])
        self.assertFalse(kw["safe_read"])

    def test_openai_timeout_reserves_cost(self):
        h = StubHTTP([RemoteError("timeout")])
        ai = OpenAI("key", h, self.db, self.cfg)
        with self.assertRaises(RemoteError):
            ai.rank(news_fixtures(NOW), [], NOW)
        self.assertGreater(self.db.api_total("openai", NOW)["cost"], 0)
        self.assertEqual(len(h.calls), 1)

    def test_openai_budget_blocks_request(self):
        self.cfg["ai"]["daily_budget_usd"] = 0.000001
        with self.assertRaises(BudgetExceeded):
            OpenAI("key", NoNetwork(), self.db, self.cfg).rank([], [], NOW)
        self.assertEqual(self.db.api_total("openai", NOW)["calls"], 0)

    def test_openai_usage_and_schema(self):
        # Retain the historical mini billing fixture when the default model changes.
        self.cfg = select_model(self.cfg, "gpt-4.1-mini-2025-04-14")
        r = dict(
            status="completed",
            usage=dict(input_tokens=1000, output_tokens=200),
            output=[
                dict(
                    type="message",
                    content=[dict(type="output_text", text='{"clusters":[]}')],
                )
            ],
        )
        self.assertEqual(OpenAI("key", StubHTTP([r]), self.db, self.cfg).rank([], [], NOW), [])
        self.assertAlmostEqual(self.db.api_total("openai", NOW)["cost"], 0.00072)

    def test_retry_after(self):
        self.assertEqual(HTTP.retry_seconds("3600"), 3600)
        self.assertEqual(HTTP.retry_seconds("bad"), 0)


class SchedulingTests(unittest.TestCase):
    def test_slots_and_gap(self):
        cfg = load()
        cfg["schedule"].update(mode="fixed", lookahead_hours=6)
        slots = slots_between(NOW, cfg, [])
        self.assertEqual(len(slots), 5)
        for a, b in zip(slots, slots[1:]):
            self.assertGreaterEqual((b - a).total_seconds(), 45 * 60)
        self.assertLess(len(slots_between(NOW, cfg, [iso(slots[0])])), 5)

    def test_weighted_length(self):
        self.assertEqual(weighted_length("中文"), 4)
        self.assertEqual(weighted_length("abc https://example.org/long"), 27)
        self.assertEqual(weighted_length("🚀"), 2)
        self.assertGreaterEqual(weighted_length("👨‍👩‍👧"), 2)

    def test_free_queue_config(self):
        cfg = load()
        cfg["buffer"]["queue_capacity"] = 20
        with self.assertRaises(ValueError):
            validate(cfg)


@unittest.skipUnless(
    os.environ.get("TEST_DATABASE_URL"),
    "PostgreSQL integration requires TEST_DATABASE_URL",
)
class PostgreSQLTests(unittest.TestCase):
    def test_schema_lock_crud_view(self):
        db = Database(os.environ["TEST_DATABASE_URL"], initialize=True)
        other = Database(os.environ["TEST_DATABASE_URL"])
        try:
            with db.lock() as a:
                self.assertTrue(a)
                with other.lock() as b:
                    self.assertFalse(b)
                db.add_news(news_fixtures(NOW), NOW)
                fresh = db.fresh_news(NOW - timedelta(hours=1), 10)
                self.assertGreaterEqual(len(fresh), 5)
                # Current observation IDs must be applied before LIMIT on PostgreSQL,
                # just as on SQLite, while the normal eligibility filters still apply.
                last_id = fresh[-1]["id"]
                sampled = db.fresh_news(NOW - timedelta(hours=1), 1, None, [last_id])
                self.assertEqual([row["id"] for row in sampled], [last_id])
                self.assertEqual(db.fresh_news(NOW - timedelta(hours=1), 1, None, []), [])
                db.reserve_api("test", "integration", "", 0, NOW)
                with db.transaction():
                    db.set_paused(True, "postgres integration", NOW)
                self.assertTrue(other.paused()["paused"])
                db.rows("SELECT * FROM daily_counts")
        finally:
            other.close()
            db.close()
