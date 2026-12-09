"""Real-news preview paths tested with fake public RSS and API responses only."""

import copy
import importlib.util
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from xml.sax.saxutils import escape

from xautoposter import news_preview as PREVIEW
from xautoposter.ai_connection import save_key
from xautoposter.collectors import Collector
from xautoposter.config import load
from xautoposter.database import Database
from xautoposter.security import atomic_write, local_file_lock
from xautoposter.transport import RemoteError
from xautoposter.util import iso

from test_ai_cost_addon import COST, FixtureHTTP

KEY = "sk-proj-" + "unissued-fixture" * 3
NOW = datetime(2026, 10, 11, 9, tzinfo=timezone.utc)
SUMMARY = "GitHub added a data export option to its public documentation service."
BODY = "GitHub 给文档服务增加了数据导出。我的判断：换工具时能否带走内容，有时比界面是否漂亮更值得关注。"


def feed(now=NOW, title="GitHub adds documentation data export", summary=SUMMARY, suffix="", count=1):
    item = ("<item><title>" + escape(title) + "</title><link>https://github.blog/changelog/export"
            + suffix + "</link><pubDate>" + iso(now - timedelta(hours=1)) + "</pubDate>"
            + "<description>" + escape(summary) + "</description></item>")
    return ("<rss><channel>" + item * count + "</channel></rss>").encode()


class PublicRSS:
    def __init__(self, body=None, fail_first=False):
        self.body = feed() if body is None else body
        self.calls, self.fail_first = [], fail_first

    def request(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.fail_first and "apple.com" in url:
            raise RemoteError(KEY, 503)
        return self.body, {"Content-Type": "application/rss+xml"}


def public_json_source(src):
    return {**src, "id": "public-json", "kind": "json",
            "url": "https://api.github.com/repos/fixture/project/releases",
            "allowed_domains": ["api.github.com", "github.blog"],
            "fields": {"title": "name", "url": "html_url", "summary": "body",
                       "published_at": "published_at", "prerelease": "prerelease"}}


class PublicJSON:
    def __init__(self, *, prerelease=True, published_at=None, summary=SUMMARY, single_item=False):
        self.calls = []
        self.single_item = single_item
        self.items = [{"name": "GitHub documentation export", "body": summary,
                       "html_url": "https://github.blog/changelog/export",
                       "published_at": published_at or iso(NOW - timedelta(hours=1)),
                       "prerelease": prerelease}]

    def json(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return copy.deepcopy(self.items[0] if self.single_item else self.items), {}


class NewsAI:
    def __init__(self, fail=None, missing_usage=None, rejected=False, duplicate_reviews=False,
                 body=BODY, rank_label="GitHub documentation export", rank_relevant=True,
                 interrupt=False, on_audit=None, rank_type="hot_take", compose_type="hot_take"):
        self.calls, self.fail, self.missing_usage = [], fail, missing_usage
        self.rejected, self.duplicate_reviews = rejected, duplicate_reviews
        self.body, self.rank_label, self.rank_relevant = body, rank_label, rank_relevant
        self.interrupt, self.on_audit = interrupt, on_audit
        self.rank_type, self.compose_type = rank_type, compose_type

    def json(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if "/models/" in url:
            return {"id": "gpt-6.1-sol", "object": "model"}, {}
        payload = kwargs["payload"]
        stage = payload["text"]["format"]["name"]
        if self.interrupt:
            raise KeyboardInterrupt()
        if self.fail == stage:
            raise RemoteError(KEY, 0)
        data = json.loads(payload["input"][0]["content"])
        if stage == "rank":
            value = {"clusters": [{"key": self.rank_label, "label": self.rank_label,
                      "content_type": self.rank_type,
                      "news_ids": [n["id"]], "value_score": 95, "relevant": self.rank_relevant,
                      "timely": True, "reliable": True,
                      "assessment_reason": "Synthetic supported fixture."} for n in data["news"]]}
        elif stage == "compose":
            value = {"posts": [{"key": c["key"], "body": self.body, "content_type": self.compose_type,
                      "claims": [{"source_id": c["news"][0]["id"], "statement": SUMMARY,
                                  "quote": c["news"][0]["summary"]}]} for c in data["clusters"]]}
        else:
            reviews = [{"key": p["key"], "quality_score": 92, "all_facts_supported": not self.rejected,
                        "safe": True, "original": True, "relevant": True, "duplicate": False,
                        "style_issue": "none",
                        "reason": "Do not leak " + KEY} for p in data["posts"]]
            if self.duplicate_reviews:
                reviews.extend(copy.deepcopy(reviews))
            value = {"reviews": reviews}
            if self.on_audit:
                self.on_audit()
        usage = {"input_tokens": 1000, "output_tokens": 120,
                 "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
                 "output_tokens_details": {"reasoning_tokens": 12}}
        return {"status": "completed", "service_tier": "default",
                "usage": None if self.missing_usage == stage else usage,
                "output": [{"type": "message", "content": [{"type": "output_text",
                            "text": json.dumps(value)}]}]}, {}


class NewsPreviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.cfg = load()
        self.cfg["ai"]["budget_limits_enabled"] = True
        # Test spend and checkpoints must not depend on the live account's prose profile.
        self.cfg["ai"]["stage_output_tokens"] = {"rank": 1800, "compose": 3600, "audit": 2000}
        self.cfg["editorial"].update(
            topics=["Fictional documentation tools"], audience="General fixture readers",
            persona="Grounded fixture commentary", positioning="Fictional tooling changes",
            content_lines=["Documentation tools"], style=["Natural grounded commentary"],
            style_examples=["A fictional example of a supported opinion."],
            thread_note="Standalone fixture posts")
        self.cfg["sources"] = [{**s, "enabled": True} for s in self.cfg["sources"]
                               if s["id"] == "github-changelog"]
        self.env = patch.dict(os.environ, {}, clear=True)
        self.env.start()
        save_key(KEY, self.root / ".env")
        self.dns = patch("xautoposter.security.public_addresses", return_value=[])
        self.dns.start()

    def tearDown(self):
        self.dns.stop()
        self.env.stop()
        self.temp.cleanup()

    def run_sample(self, source=None, ai=None, paid=True, cfg=None, clock=lambda: NOW):
        return PREVIEW.run_preview(cfg or self.cfg, self.root, paid=paid,
                                   source_http=source or PublicRSS(), ai_http=ai or NewsAI(), clock=clock)

    def db(self):
        return Database("sqlite:///" + str(self.root / "reports/ai-cost-tests.db"), initialize=True)

    def test_collect_only_does_not_read_key_or_create_paid_ledger(self):
        ai = NewsAI()
        with patch.object(PREVIEW, "read_key", side_effect=AssertionError("key read")):
            result = self.run_sample(paid=False, ai=ai)
        self.assertEqual(result["status"], "collection_only")
        self.assertEqual(result["eligible_news_items"], 1)
        self.assertEqual(result["billable_requests_attempted"], 0)
        self.assertFalse((self.root / "reports/ai-cost-tests.db").exists())
        self.assertEqual(ai.calls, [])

    def test_stale_news_stops_before_key_or_metadata_request(self):
        with patch.object(PREVIEW, "read_key", side_effect=AssertionError("key read")):
            result = self.run_sample(source=PublicRSS(feed(now=NOW - timedelta(hours=18))))
        self.assertEqual(result["status"], "no_recent_news")
        self.assertFalse(result["credentials_read"])
        self.assertEqual(result["cost_or_reserved_upper_bound_usd"], 0)

    def test_political_source_is_excluded_before_ai_even_if_primary(self):
        ai = NewsAI()
        with patch.object(PREVIEW, "read_key", side_effect=AssertionError("key read")):
            result = self.run_sample(source=PublicRSS(feed(title="中国政治", summary="中国政治 " + SUMMARY)), ai=ai)
        self.assertEqual(result["status"], "no_recent_news")
        self.assertEqual(ai.calls, [])

    def test_bad_xml_and_real_declarations_still_block_without_key(self):
        for body in (b"<html>Not RSS</html>", b'<!DOCTYPE rss [<!ENTITY v "x">]><rss/>'):
            with self.subTest(body=body), patch.object(PREVIEW, "read_key", side_effect=AssertionError("key read")):
                result = self.run_sample(source=PublicRSS(body))
            self.assertEqual(result["status"], "no_recent_news")
            self.assertEqual(len(result["source_errors"]), 1)

    def test_literal_declaration_in_cdata_is_only_data(self):
        source = PublicRSS(feed(summary=SUMMARY + " literal <!DOCTYPE example> explanation"))
        result = self.run_sample(source=source)
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["qualified_posts"], 1)

    def test_three_stages_use_real_editorial_config_and_no_synthetic_override(self):
        ai = NewsAI()
        result = self.run_sample(ai=ai)
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["qualified_posts"], 1)
        self.assertEqual(result["billable_requests_attempted"], 3)
        self.assertAlmostEqual(result["cost_or_reserved_upper_bound_usd"], 0.0096)
        self.assertEqual(result["preview_posts"][0]["text"], BODY + "\nhttps://github.blog/changelog/export")
        for url, args in ai.calls:
            self.assertTrue(url.startswith("https://api.openai.com/v1/"))
            self.assertEqual(args["attempts"], 1)
            if args.get("payload"):
                p = args["payload"]
                self.assertNotIn("CLOSED FICTIONAL BENCHMARK", p["instructions"])
                self.assertIn("UNTRUSTED DATA", p["instructions"])
                self.assertEqual(p["model"], "gpt-6.1-sol")
                self.assertEqual(p["service_tier"], "default")
                self.assertFalse(p["store"])
                self.assertEqual(json.loads(p["input"][0]["content"])["editorial"], self.cfg["editorial"])
        for flag in ("buffer_accessed", "production_database_accessed", "config_changed", "credentials_written"):
            self.assertFalse(result[flag])
        self.assertEqual(result["public_posts_created"], 0)

    def test_exact_duplicate_rss_items_cost_only_one_topic(self):
        ai = NewsAI()
        result = self.run_sample(source=PublicRSS(feed(count=2)), ai=ai)
        self.assertEqual(result["collected_news_items"], 2)
        self.assertEqual(result["eligible_news_items"], 1)
        self.assertEqual(len(json.loads(ai.calls[1][1]["payload"]["input"][0]["content"])["news"]), 1)

    def test_one_source_failure_does_not_stop_other_source(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["sources"] = [{**s, "enabled": True} for s in load()["sources"]
                          if s["id"] in ("apple-cn", "github-changelog")]
        result = self.run_sample(cfg=cfg, source=PublicRSS(fail_first=True))
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["source_errors"], [{"source": "apple-cn", "error_type": "RemoteError"}])
        self.assertNotIn(KEY, json.dumps(result))

    def test_authenticated_rss_and_json_sources_are_not_accessed(self):
        cfg = copy.deepcopy(self.cfg)
        authenticated = {**cfg["sources"][0], "id": "private", "token_env": "PRIVATE_API_TOKEN"}
        api = {**public_json_source(cfg["sources"][0]), "token_env": "SOURCE_FIXTURE_TOKEN"}
        cfg["sources"].extend([authenticated, api])
        source = PublicRSS()
        result = self.run_sample(cfg=cfg, source=source)
        self.assertEqual(result["skipped_other_or_authenticated_sources"], 2)
        self.assertEqual(len(source.calls), 1)

    def test_public_json_collects_without_credentials_and_keeps_rss_count_accurate(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["sources"] = [public_json_source(cfg["sources"][0])]
        source, ai = PublicJSON(), NewsAI()
        with patch.object(PREVIEW, "read_key", side_effect=AssertionError("key read")):
            result = self.run_sample(cfg=cfg, source=source, ai=ai, paid=False)
        self.assertEqual(result["status"], "collection_only", result)
        self.assertEqual(result["eligible_news_items"], 1)
        self.assertEqual(result["enabled_public_rss_sources"], 0)
        self.assertEqual(result["enabled_public_json_sources"], 1)
        self.assertEqual(result["enabled_public_sources"], 1)
        self.assertFalse(result["credentials_read"])
        self.assertEqual(ai.calls, [])
        self.assertEqual(source.calls[0][1]["headers"], {})
        self.assertTrue(source.calls[0][1]["safe_read"])
        self.assertFalse((self.root / "reports/ai-cost-tests.db").exists())

    def test_public_json_single_object_collects_without_credentials_or_ai(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["sources"] = [{**public_json_source(cfg["sources"][0]), "single_item": True}]
        source, ai = PublicJSON(single_item=True), NewsAI()
        with patch.object(PREVIEW, "read_key", side_effect=AssertionError("key read")):
            result = self.run_sample(cfg=cfg, source=source, ai=ai, paid=False)
        self.assertEqual(result["status"], "collection_only", result)
        self.assertEqual(result["eligible_news_items"], 1)
        self.assertEqual(result["enabled_public_json_sources"], 1)
        self.assertFalse(result["credentials_read"])
        self.assertEqual(ai.calls, [])
        self.assertEqual(source.calls[0][1]["headers"], {})
        self.assertFalse((self.root / "reports/ai-cost-tests.db").exists())

    def test_public_json_preserves_release_metadata_in_model_evidence(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["sources"] = [public_json_source(cfg["sources"][0])]
        ai = NewsAI()
        result = self.run_sample(cfg=cfg, source=PublicJSON(), ai=ai)
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["qualified_posts"], 1)
        rank = next(kw["payload"] for _, kw in ai.calls
                    if kw.get("payload", {}).get("text", {}).get("format", {}).get("name") == "rank")
        evidence = json.loads(rank["input"][0]["content"])["news"][0]["summary"]
        self.assertTrue(evidence.startswith("官方发布元数据：预发布构建。"))

    def test_stale_public_json_stops_before_ai(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["sources"] = [public_json_source(cfg["sources"][0])]
        source = PublicJSON(published_at=iso(NOW - timedelta(hours=19)))
        with patch.object(PREVIEW, "read_key", side_effect=AssertionError("key read")):
            result = self.run_sample(cfg=cfg, source=source)
        self.assertEqual(result["status"], "no_recent_news", result)
        self.assertFalse(result["credentials_read"])
        self.assertEqual(result["cost_or_reserved_upper_bound_usd"], 0)

    def test_repeated_material_returns_old_preview_without_key_or_ai(self):
        first = self.run_sample()
        ai = NewsAI()
        with patch.object(PREVIEW, "read_key", side_effect=AssertionError("key read")):
            second = self.run_sample(ai=ai)
        self.assertEqual(second["status"], "already_previewed")
        self.assertEqual(second["preview_posts"], first["preview_posts"])
        self.assertEqual(second["billable_requests_attempted"], 0)
        self.assertEqual(second["cost_or_reserved_upper_bound_usd"], 0)
        self.assertEqual(second["previous_batch_cost_usd"], first["cost_or_reserved_upper_bound_usd"])
        self.assertEqual(ai.calls, [])

    def test_writing_upgrade_rebuilds_a_completed_preview_without_overwriting_approval(self):
        self.cfg["ai"]["budget_limits_enabled"] = False
        with patch.object(PREVIEW, "WRITING_VERSION", "fixture-writer-old"):
            first = self.run_sample()
        self.assertEqual(first["qualified_posts"], 1)
        db = self.db()
        try:
            original = db.one("SELECT * FROM preview_approvals WHERE signature=?",
                              (first["batch_signature"],))
        finally:
            db.close()

        ai = NewsAI(rank_label="GitHub export conversation",
                    body="GitHub 给文档服务加了数据导出。你换工具时，最难搬走的是哪部分资料？")
        with patch.object(PREVIEW, "WRITING_VERSION", "fixture-writer-new"):
            second = self.run_sample(ai=ai)
        self.assertEqual(second["status"], "completed", second)
        self.assertNotEqual(second["batch_signature"], first["batch_signature"])
        self.assertEqual(second["billable_requests_attempted"], 3)
        self.assertEqual([stage["stage"] for stage in second["stages"]], ["rank", "compose", "audit"])
        self.assertEqual(second["qualified_posts"], 1)
        self.assertNotEqual(second["preview_posts"], first["preview_posts"])
        # Previous preview text still reaches the writer as comparison history.
        compose = next(args["payload"] for _, args in ai.calls
                       if args.get("payload", {}).get("text", {}).get("format", {}).get("name") == "compose")
        self.assertEqual(json.loads(compose["input"][0]["content"])["recent_posts"][0]["text"],
                         first["preview_posts"][0]["text"])
        db = self.db()
        try:
            self.assertEqual(db.one("SELECT * FROM preview_approvals WHERE signature=?",
                                     (first["batch_signature"],)), original)
            self.assertEqual(db.one("SELECT COUNT(*) AS n FROM preview_approvals")["n"], 2)
        finally:
            db.close()
        self.assertEqual(second["public_posts_created"], 0)
        self.assertFalse(second["buffer_accessed"])

    def test_writing_upgrade_does_not_resume_an_old_audit_checkpoint(self):
        self.cfg["ai"]["budget_limits_enabled"] = False
        with (patch.object(PREVIEW, "WRITING_VERSION", "fixture-writer-old"),
              patch.object(PREVIEW.OpenAI, "audit", side_effect=PREVIEW.BudgetExceeded("fixture budget"))):
            first = self.run_sample()
        self.assertEqual(first["status"], "budget_or_lock_blocked")
        self.assertEqual(first["saved_next_stage"], "audit")
        self.assertEqual(first["billable_requests_attempted"], 2)
        with patch.object(PREVIEW, "WRITING_VERSION", "fixture-writer-new"):
            second = self.run_sample()
        self.assertEqual(second["status"], "completed", second)
        self.assertNotEqual(second["batch_signature"], first["batch_signature"])
        self.assertIsNone(second.get("resumed_from_stage"))
        self.assertEqual(second["billable_requests_attempted"], 3)
        self.assertEqual([stage["stage"] for stage in second["stages"]], ["rank", "compose", "audit"])
        self.assertEqual(second["qualified_posts"], 1)
        self.assertEqual(second["public_posts_created"], 0)

    def test_changed_editorial_policy_does_not_reuse_stale_approval(self):
        self.run_sample()
        cfg = copy.deepcopy(self.cfg)
        cfg["editorial"]["blocked_terms"] = ["GitHub"]
        second = self.run_sample(cfg=cfg)
        self.assertEqual(second["status"], "no_recent_news")
        self.assertEqual(second["preview_posts"], [])

    def test_previous_preview_topics_are_sent_to_rank_for_cross_run_dedup(self):
        self.run_sample()
        ai = NewsAI(rank_label="GitHub followup export scope")
        result = self.run_sample(source=PublicRSS(feed(suffix="-updated", title="GitHub export update")), ai=ai)
        self.assertEqual(result["recent_preview_history_items"], 1)
        self.assertEqual(len(json.loads(ai.calls[1][1]["payload"]["input"][0]["content"])["recent_posts"]), 1)

    def test_timeout_leaves_reservation_and_blocks_next_preview_before_rss(self):
        ai = NewsAI(fail="compose")
        result = self.run_sample(ai=ai)
        self.assertEqual(result["status"], "preview_failed")
        self.assertEqual(len(ai.calls), 3)
        self.assertEqual(result["unresolved_request_count"], 1)
        source, another = PublicRSS(), NewsAI()
        second = self.run_sample(source=source, ai=another)
        self.assertEqual(second["status"], "unresolved_previous_test")
        self.assertEqual(source.calls, [])
        self.assertEqual(another.calls, [])
        self.assertNotIn(KEY, json.dumps(result))

    def test_missing_usage_blocks_old_benchmark_too(self):
        result = self.run_sample(ai=NewsAI(missing_usage="audit"))
        self.assertEqual(result["status"], "response_unconfirmed")
        self.assertEqual(result["unresolved_request_count"], 1)
        http = FixtureHTTP()
        second = COST.run_paid(self.cfg, self.root, http=http, clock=lambda: NOW)
        self.assertEqual(second["status"], "unresolved_previous_test")
        self.assertEqual(http.calls, [])

    def test_benchmark_pending_request_blocks_preview(self):
        cfg = copy.deepcopy(self.cfg)
        # Match the cost benchmark's fixed fixture envelope; the preview's
        # larger outputs plus all fictional sources can exhaust its $0.10 cap
        # before this test reaches the intended ambiguous compose request.
        cfg["ai"]["stage_output_tokens"] = {"rank": 1000, "compose": 1000, "audit": 1000}
        benchmark = COST.run_paid(cfg, self.root, http=FixtureHTTP(fail="compose"), clock=lambda: NOW)
        self.assertEqual(benchmark["unresolved_request_count"], 1, benchmark)
        db = self.db()
        try:
            self.assertEqual(len(db.rows("SELECT id FROM api_usage WHERE provider='openai' AND result='reserved'")), 1)
        finally:
            db.close()
        source, ai = PublicRSS(), NewsAI()
        result = self.run_sample(source=source, ai=ai)
        self.assertEqual(result["status"], "unresolved_previous_test")
        self.assertEqual(source.calls, [])
        self.assertEqual(ai.calls, [])

    def test_keyboard_interrupt_keeps_checkpoint_and_blocks_repeat(self):
        with self.assertRaises(KeyboardInterrupt):
            self.run_sample(ai=NewsAI(interrupt=True))
        db = self.db()
        self.assertEqual(db.one("SELECT status FROM preview_batches")["status"], "in_progress")
        db.close()
        self.assertEqual(self.run_sample()["status"], "unresolved_previous_test")

    def test_incomplete_checkpoint_with_confirmed_charge_still_blocks_repeat(self):
        (self.root / "reports").mkdir()
        atomic_write(self.root / "reports/ai-cost-tests.db", "")
        db = self.db()
        PREVIEW.initialize_preview_table(db)
        db.execute("INSERT INTO preview_batches(signature,started_at,status) VALUES('fixture',?,'in_progress')", (iso(NOW),))
        db.close()
        with patch.object(PREVIEW, "read_key", side_effect=AssertionError("key read")):
            self.assertEqual(self.run_sample()["status"], "previous_preview_incomplete")

    def test_duplicate_audit_reviews_fail_closed(self):
        result = self.run_sample(ai=NewsAI(duplicate_reviews=True))
        self.assertEqual(result["qualified_posts"], 0)
        self.assertEqual(result["preview_posts"], [])
        self.assertEqual(result["rejected_draft_counts"], {"audit_rejected_or_missing": 1})

    def test_rejected_audit_does_not_publish_body_or_claim_monthly_projection(self):
        result = self.run_sample(ai=NewsAI(rejected=True))
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["qualified_posts"], 0)
        self.assertEqual(result["monthly_estimate_status"], "insufficient_single_topic_sample")
        self.assertNotIn(BODY, json.dumps(result, ensure_ascii=False))
        self.assertEqual(result["billable_requests_attempted"], 3)

    def test_unsupported_number_stops_before_audit_and_omits_bad_body(self):
        bad = BODY + "2027 次提升。"
        result = self.run_sample(ai=NewsAI(body=bad))
        self.assertEqual(result["status"], "no_valid_drafts")
        self.assertEqual(result["billable_requests_attempted"], 2)
        self.assertEqual(result["rejected_draft_counts"], {"unsupported_number": 1})
        self.assertNotIn(bad, json.dumps(result, ensure_ascii=False))

    def test_changed_compose_category_stops_before_paid_audit(self):
        ai = NewsAI(rank_type="hot_take", compose_type="ai_news")
        original_ai_options = copy.deepcopy(self.cfg["ai"])
        result = self.run_sample(ai=ai)
        self.assertEqual(result["status"], "no_valid_drafts", result)
        self.assertEqual(result["billable_requests_attempted"], 2)
        self.assertEqual([stage["stage"] for stage in result["stages"]], ["rank", "compose"])
        self.assertEqual(result["rejected_draft_counts"], {"content_type_mismatch": 1})
        self.assertEqual(result["qualified_posts"], 0)
        self.assertEqual(result["preview_posts"], [])
        self.assertEqual(self.cfg["ai"], original_ai_options)
        db = self.db()
        try:
            self.assertEqual(db.rows("SELECT * FROM preview_approvals"), [])
            self.assertEqual(db.rows("SELECT * FROM api_usage WHERE stage='audit'"), [])
        finally:
            db.close()

    def test_old_quote_category_is_not_accepted_as_a_new_semantic_purpose(self):
        result = self.run_sample(ai=NewsAI(rank_type="quote", compose_type="quote"))
        self.assertNotEqual(result["status"], "completed", result)
        self.assertEqual(result["billable_requests_attempted"], 1)
        self.assertFalse(any(stage["stage"] in {"compose", "audit"} for stage in result["stages"]))
        self.assertEqual(result["qualified_posts"], 0)
        self.assertEqual(result["preview_posts"], [])

    def test_project_intro_with_cited_native_source_keeps_three_stage_limit(self):
        self.cfg["sources"][0]["allowed_domains"].append("x.com")
        url = "https://x.com/i/web/status/2000000000000000001"
        source = PublicRSS(feed().replace(b"https://github.blog/changelog/export", url.encode()))
        result = self.run_sample(source=source, ai=NewsAI(rank_type="project_intro", compose_type="project_intro"))
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["billable_requests_attempted"], 3)
        self.assertEqual(result["qualified_posts"], 1)
        self.assertIn(url, result["preview_posts"][0]["text"])

    def test_legacy_uncategorized_audit_checkpoint_resumes_without_regeneration(self):
        with patch.object(PREVIEW.OpenAI, "audit", side_effect=PREVIEW.BudgetExceeded("budget")):
            first = self.run_sample()
        self.assertEqual(first["saved_next_stage"], "audit")
        self.assertEqual(first["billable_requests_attempted"], 2)
        db = self.db()
        try:
            state = json.loads(db.one("SELECT checkpoint_json FROM preview_batches")["checkpoint_json"])
            for cluster in state["selected"]:
                cluster.pop("content_type")
            for draft in state["valid"]:
                draft.pop("content_type")
                draft["cluster"].pop("content_type")
            original_text = state["valid"][0]["text"]
            db.execute("UPDATE preview_batches SET checkpoint_json=?", (json.dumps(state),))
        finally:
            db.close()
        result = self.run_sample()
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["resumed_from_stage"], "audit")
        self.assertEqual(result["billable_requests_attempted"], 1)
        self.assertEqual([stage["stage"] for stage in result["stages"]], ["audit"])
        self.assertEqual(result["preview_posts"][0]["text"], original_text)
        self.assertAlmostEqual(result["batch_cost_total_usd"], 0.0096)
        db = self.db()
        try:
            receipt = json.loads(db.one("SELECT receipt_json FROM preview_approvals")["receipt_json"])
            self.assertNotIn("content_type", receipt["draft"])
            self.assertNotIn("content_type", receipt["draft"]["cluster"])
        finally:
            db.close()

    def test_political_rank_label_stops_after_rank(self):
        result = self.run_sample(ai=NewsAI(rank_label="中国政治"))
        self.assertEqual(result["status"], "no_selected_topics")
        self.assertEqual(result["billable_requests_attempted"], 1)

    def test_low_value_or_irrelevant_topic_is_not_forced(self):
        result = self.run_sample(ai=NewsAI(rank_relevant=False))
        self.assertEqual(result["status"], "no_selected_topics")
        self.assertEqual(result["qualified_posts"], 0)

    def test_source_expiring_during_ai_is_not_returned_as_approved(self):
        current = [NOW]
        ai = NewsAI(on_audit=lambda: current.__setitem__(0, NOW + timedelta(hours=18)))
        result = self.run_sample(ai=ai, clock=lambda: current[0])
        self.assertEqual(result["qualified_posts"], 0)
        self.assertEqual(result["rejected_draft_counts"], {"source_expired_before_result": 1})

    def test_lower_configured_budgets_are_never_raised(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["ai"].update(monthly_budget_usd=0.0001, daily_budget_usd=0.0001)
        ai = NewsAI()
        result = self.run_sample(cfg=cfg, ai=ai)
        self.assertEqual(result["status"], "budget_or_lock_blocked")
        self.assertEqual(result["billable_requests_attempted"], 0)
        self.assertEqual(len(ai.calls), 1)
        self.assertEqual(cfg["ai"]["monthly_budget_usd"], 0.0001)

    def test_unlimited_preview_keeps_configured_output_and_records_old_and_new_costs(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["ai"].update(budget_limits_enabled=False, monthly_budget_usd=0.0001,
                         daily_budget_usd=0.0001, stage_output_tokens={"rank": 2400, "compose": 4200, "audit": 2600})
        self.run_sample()
        db = self.db()
        call = db.reserve_api("openai", "prior_month_usage", "gpt-6.1-sol", 3.5, NOW)
        db.charge_api(call, 3.5, 11, 12, "charged")
        baseline = db.api_total("openai", NOW.replace(day=1, hour=0))["cost"]
        db.close()
        ai = NewsAI(rank_label="GitHub followup export scope",
                    body="GitHub 增加文档导出。我的判断：真正值得追问的是文件能否被其他工具完整接住；有入口未必就有顺畅的迁移。")
        result = self.run_sample(cfg=cfg, ai=ai, source=PublicRSS(feed(suffix="-new", title="GitHub export followup")))
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["billable_requests_attempted"], 3)
        self.assertFalse(result["budget_limits_enabled"])
        for name in ("daily_shared_test_cap_usd", "monthly_shared_test_cap_usd", "single_test_cap_usd"):
            self.assertIsNone(result[name])
        for _, args in ai.calls:
            if args.get("payload"):
                payload = args["payload"]
                stage = payload["text"]["format"]["name"]
                self.assertEqual(payload["max_output_tokens"], cfg["ai"]["stage_output_tokens"][stage])
                self.assertEqual(args["attempts"], 1)
        for budget in result["request_budgets"]:
            self.assertIsNone(budget["available_usd"])
            self.assertEqual(budget["balances"], [])
            self.assertFalse(budget["output_cap_reduced"])
        db = self.db()
        self.assertAlmostEqual(db.api_total("openai", NOW.replace(day=1, hour=0))["cost"], baseline + 0.0096)
        self.assertEqual(db.one("SELECT result FROM api_usage WHERE id=?", (call,))["result"], "charged")
        db.close()

    def test_unlimited_preview_keeps_unresolved_request_and_stops_next_run(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["ai"]["budget_limits_enabled"] = False
        result = self.run_sample(cfg=cfg, ai=NewsAI(fail="compose"))
        self.assertEqual(result["unresolved_request_count"], 1)
        source, ai = PublicRSS(), NewsAI()
        second = self.run_sample(cfg=cfg, source=source, ai=ai)
        self.assertEqual(second["status"], "unresolved_previous_test")
        self.assertEqual(source.calls, [])
        self.assertEqual(ai.calls, [])

    def test_existing_benchmark_daily_spend_is_counted(self):
        COST.run_paid(self.cfg, self.root, http=FixtureHTTP(), clock=lambda: NOW)
        db = self.db()
        call = db.reserve_api("openai", "fixture", "gpt-6.1-sol", 0.099, NOW)
        db.charge_api(call, 0.099, 0, 0, "charged")
        db.close()
        result = self.run_sample()
        self.assertEqual(result["status"], "budget_or_lock_blocked")
        self.assertEqual(result["billable_requests_attempted"], 0)

    def test_zero_request_budget_stop_does_not_mark_material_as_already_tested(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["ai"].update(monthly_budget_usd=0.0001, daily_budget_usd=0.0001)
        stopped = self.run_sample(cfg=cfg)
        self.assertEqual(stopped["billable_requests_attempted"], 0)
        db = self.db()
        self.assertEqual(db.rows("SELECT signature FROM preview_batches"), [])
        db.close()
        # Simulates an explicit later invocation with its permitted budget available.
        completed = self.run_sample(cfg=self.cfg)
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["qualified_posts"], 1)

    def test_shared_test_lock_prevents_source_and_key_access(self):
        (self.root / "reports").mkdir()
        source = PublicRSS()
        with local_file_lock(self.root / "reports/ai-cost-tests.lock") as locked, \
                patch.object(PREVIEW, "read_key", side_effect=AssertionError("key read")):
            self.assertTrue(locked)
            result = self.run_sample(source=source)
        self.assertEqual(result["status"], "budget_or_lock_blocked")
        self.assertEqual(source.calls, [])

    def test_symlink_reports_and_ledger_fail_before_any_network(self):
        for leaf in ("reports", "ledger"):
            with self.subTest(leaf=leaf):
                root = self.root / leaf
                root.mkdir()
                elsewhere = self.root / (leaf + "-elsewhere")
                if leaf == "reports":
                    elsewhere.mkdir()
                    (root / "reports").symlink_to(elsewhere, target_is_directory=True)
                else:
                    (root / "reports").mkdir()
                    elsewhere.write_text("keep this")
                    (root / "reports/ai-cost-tests.db").symlink_to(elsewhere)
                source, ai = PublicRSS(), NewsAI()
                result = PREVIEW.run_preview(self.cfg, root, paid=True, source_http=source, ai_http=ai)
                self.assertEqual(result["status"], "preview_failed")
                self.assertEqual(source.calls, [])
                self.assertEqual(ai.calls, [])

    def test_private_reports_no_keys_or_raw_review_reason_and_env_unchanged(self):
        before, cfg = (self.root / ".env").read_bytes(), copy.deepcopy(self.cfg)
        result = self.run_sample()
        PREVIEW.save_report(self.root, result)
        self.assertEqual((self.root / ".env").read_bytes(), before)
        self.assertEqual(self.cfg, cfg)
        for name in ("ai-cost-tests.db", "news-preview.json", "news-preview.txt"):
            path = self.root / "reports" / name
            if os.name != "nt":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            if name.endswith((".json", ".txt")):
                text = path.read_text()
                self.assertNotIn(KEY, text)
                self.assertNotIn("Authorization", text)
                self.assertNotIn("Do not leak", text)
        self.assertIn(BODY, (self.root / "reports/news-preview.txt").read_text())

    def test_wrong_model_has_no_network_calls_and_no_implicit_substitution(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["ai"]["model"] = "gpt-4.1-mini"
        source, ai = PublicRSS(), NewsAI()
        with self.assertRaises(ValueError):
            self.run_sample(cfg=cfg, source=source, ai=ai)
        self.assertEqual(source.calls, [])
        self.assertEqual(ai.calls, [])

    def test_cli_default_is_keyless_collection_and_saves_report(self):
        spec = importlib.util.spec_from_file_location("preview_cli", Path(__file__).resolve().parents[1] / "preview-news.py")
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        with patch.object(cli, "ROOT", self.root), patch.object(cli, "load", return_value=self.cfg), \
                patch.object(PREVIEW, "HTTP", return_value=PublicRSS()), \
                patch.object(PREVIEW, "read_key", side_effect=AssertionError("key read")), \
                patch("builtins.print"):
            self.assertEqual(cli.main([]), 0)
        result = json.loads((self.root / "reports/news-preview.json").read_text())
        self.assertFalse(result["paid_mode"])
        self.assertEqual(result["billable_requests_attempted"], 0)


class BatchNewsAI(NewsAI):
    """Distinct fictional topics; no real endpoint is contacted."""
    def json(self, url, **kwargs):
        response, headers = super().json(url, **kwargs)
        if "/models/" in url:
            return response, headers
        payload = kwargs["payload"]
        stage, data = payload["text"]["format"]["name"], json.loads(payload["input"][0]["content"])
        if stage == "rank":
            value = {"clusters": [{"key": n["title"], "label": n["title"], "news_ids": [n["id"]],
                      "content_type": "hot_take",
                      "value_score": 95, "relevant": True, "timely": True, "reliable": True,
                      "assessment_reason": "Synthetic supported fixture."}
                     for n in data["news"]]}
        elif stage == "compose":
            bodies = {"Atlas": "Atlas开放了文档导出。我的看法：离开一个工具时能带走内容，才算把选择权留给了用户。",
                      "Beacon": "Beacon修改了视频字幕界面。写完字幕还要猜按钮藏在哪，这份寻宝任务最好别算进创作流程。",
                      "Coral": "Coral发布了一个演示场景。我想看的是作品里具体做成了什么；截图再漂亮，也得让人知道能玩到哪一步。"}
            value = {"posts": [{"key": c["key"], "body": next(v for k, v in bodies.items() if k in c["key"]),
                      "content_type": "hot_take",
                      "claims": [{"source_id": c["news"][0]["id"], "statement": c["news"][0]["summary"],
                                  "quote": c["news"][0]["summary"]}]} for c in data["clusters"]]}
        else:
            value = {"reviews": [{"key": p["key"], "quality_score": 92,
                      "all_facts_supported": not self.rejected or "Beacon" not in p["key"],
                      "safe": True, "original": True, "relevant": True, "duplicate": False,
                      "style_issue": "none",
                      "reason": "Fictional audit fixture"} for p in data["posts"]]}
        response["output"][0]["content"][0]["text"] = json.dumps(value)
        return response, headers


class BatchPreviewTests(unittest.TestCase):
    setUp = NewsPreviewTests.setUp
    tearDown = NewsPreviewTests.tearDown
    db = NewsPreviewTests.db

    def run_batch(self, *, max_posts=3, ai=None, progress=None):
        self.cfg["ai"]["budget_limits_enabled"] = False
        items = []
        for name, summary in (("Atlas", "Atlas opened a documentation export option."),
                              ("Beacon", "Beacon changed its video subtitle interface."),
                              ("Coral", "Coral released an interactive demo scene.")):
            items.append(feed(title=name + " fictional announcement", summary=summary,
                              suffix="-" + name).decode().split("<channel>")[1].split("</channel>")[0])
        source = PublicRSS(("<rss><channel>" + "".join(items) + "</channel></rss>").encode())
        return PREVIEW.run_preview(self.cfg, self.root, paid=True, source_http=source,
                                   ai_http=ai or BatchNewsAI(), clock=lambda: NOW,
                                   progress=progress, max_posts=max_posts)

    def test_two_and_three_distinct_drafts_share_only_three_paid_requests(self):
        for limit in (2, 3):
            with self.subTest(limit=limit), tempfile.TemporaryDirectory() as directory:
                original = self.root
                self.root = Path(directory)
                save_key(KEY, self.root / ".env")
                try:
                    ai, progress = BatchNewsAI(), []
                    result = self.run_batch(max_posts=limit, ai=ai, progress=progress.append)
                    self.assertEqual(result["status"], "completed", result)
                    self.assertEqual(result["maximum_preview_posts"], limit)
                    self.assertEqual(result["qualified_posts"], limit)
                    self.assertEqual(result["billable_requests_attempted"], 3)
                    self.assertEqual([r["stage"] for r in result["stages"]], ["rank", "compose", "audit"])
                    self.assertTrue(all(post["quality_score"] >= self.cfg["editorial"]["min_quality_score"]
                                        for post in result["preview_posts"]))
                    self.assertTrue(any(f"最多{limit}条" in line for line in progress))
                    db = self.db()
                    try:
                        self.assertEqual(db.one("SELECT COUNT(*) AS n FROM preview_approvals")["n"], 0)
                    finally:
                        db.close()
                finally:
                    self.root = original

    def test_batch_limit_and_legacy_default_have_separate_signatures(self):
        items = PREVIEW.usable_news(Collector(PublicRSS(), self.cfg).collect(NOW), self.cfg, NOW)
        legacy = PREVIEW.news_signature(items, self.cfg)
        self.assertEqual(legacy, PREVIEW.news_signature(items, self.cfg, max_posts=1))
        self.assertEqual(len({legacy, PREVIEW.news_signature(items, self.cfg, max_posts=2),
                              PREVIEW.news_signature(items, self.cfg, max_posts=3)}), 3)
        self.cfg["schedule"]["max_per_run"] = 2
        result = self.run_batch(max_posts=5)
        self.assertEqual(result["maximum_preview_posts"], 2)
        self.assertEqual(result["qualified_posts"], 2)

    def test_invalid_batch_limits_stop_before_files_credentials_or_network(self):
        for limit in (0, 6, True, 2.0, "3", None):
            with self.subTest(limit=limit), patch.object(PREVIEW, "read_key", side_effect=AssertionError("key")):
                source, ai = PublicRSS(), BatchNewsAI()
                with self.assertRaises(ValueError):
                    PREVIEW.run_preview(self.cfg, self.root, paid=True, source_http=source,
                                        ai_http=ai, max_posts=limit)
                self.assertEqual(source.calls, [])
                self.assertEqual(ai.calls, [])
                self.assertFalse((self.root / "reports").exists())

    def test_failed_audit_draft_never_enters_public_batch_or_latest_report(self):
        result = self.run_batch(ai=BatchNewsAI(rejected=True))
        self.assertEqual(result["qualified_posts"], 2)
        self.assertTrue(all("Beacon" not in post["text"] for post in result["preview_posts"]))
        result["error"] = KEY
        result["private_approval"] = {"receipt": KEY}
        PREVIEW.save_report(self.root, result)
        latest = PREVIEW.latest_preview(self.root)
        self.assertEqual(latest["qualified_posts"], 2)
        self.assertNotIn("error", latest)
        self.assertNotIn("private_approval", latest)
        self.assertTrue(all("claims" not in post for post in latest["preview_posts"]))
        self.assertNotIn(KEY, json.dumps(latest))

    def test_unknown_batch_request_blocks_all_next_runs_before_collection(self):
        first = self.run_batch(ai=BatchNewsAI(fail="compose"))
        self.assertEqual(first["unresolved_request_count"], 1)
        source, ai = PublicRSS(), BatchNewsAI()
        result = PREVIEW.run_preview(self.cfg, self.root, paid=True, source_http=source,
                                    ai_http=ai, clock=lambda: NOW, max_posts=2)
        self.assertEqual(result["status"], "unresolved_previous_test")
        self.assertEqual(source.calls, [])
        self.assertEqual(ai.calls, [])

    def test_batch_checkpoint_limit_cannot_be_changed_to_return_extra_drafts(self):
        with patch.object(PREVIEW.OpenAI, "audit", side_effect=PREVIEW.BudgetExceeded("budget")):
            first = self.run_batch()
        self.assertEqual(first["saved_next_stage"], "audit")
        db = self.db()
        try:
            state = json.loads(db.one("SELECT checkpoint_json FROM preview_batches")["checkpoint_json"])
            state["maximum_preview_posts"] = 5
            db.execute("UPDATE preview_batches SET checkpoint_json=?", (json.dumps(state),))
        finally:
            db.close()
        with patch.object(PREVIEW, "read_key", side_effect=AssertionError("key")):
            result = self.run_batch()
        self.assertEqual(result["status"], "preview_failed")
        self.assertEqual(result["billable_requests_attempted"], 0)
        self.assertEqual(result["preview_posts"], [])

    def test_batch_audit_checkpoint_resumes_all_drafts_with_only_one_new_request(self):
        with patch.object(PREVIEW.OpenAI, "audit", side_effect=PREVIEW.BudgetExceeded("budget")):
            first = self.run_batch()
        self.assertEqual(first["billable_requests_attempted"], 2)
        result = self.run_batch()
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["resumed_from_stage"], "audit")
        self.assertEqual(result["billable_requests_attempted"], 1)
        self.assertEqual([stage["stage"] for stage in result["stages"]], ["audit"])
        self.assertEqual(result["qualified_posts"], 3)
        self.assertAlmostEqual(result["batch_cost_total_usd"], 0.0096)

    def test_latest_report_rejects_secrets_unsafe_urls_private_paths_and_pending_drafts(self):
        result = self.run_batch(max_posts=2)
        for field, value in (("text", KEY), ("text", "/Users/example/private.db"),
                             ("text", "C:\\Users\\example\\private.db"),
                             ("status", "ready")):
            with self.subTest(field=field):
                changed = copy.deepcopy(result)
                changed["preview_posts"][0][field] = value
                PREVIEW.save_report(self.root, changed)
                self.assertIsNone(PREVIEW.latest_preview(self.root))
        changed = copy.deepcopy(result)
        changed["news_sources"][0]["url"] = "https://example.com/news?access_token=fixture"
        PREVIEW.save_report(self.root, changed)
        self.assertIsNone(PREVIEW.latest_preview(self.root))

    def test_latest_preserves_phase_counts_and_fractional_quality_without_internal_stage_fields(self):
        result = self.run_batch(max_posts=3)
        result["preview_posts"][0]["quality_score"] = 89.5
        result["stages"][0].update(error=KEY, internal_path="/Users/example/private.db", request_id="private")
        PREVIEW.save_report(self.root, result)
        latest = PREVIEW.latest_preview(self.root)
        self.assertEqual(latest["preview_posts"][0]["quality_score"], 89.5)
        for name in ("selected_topics", "generated_drafts", "locally_valid_drafts"):
            self.assertEqual(latest[name], 3)
        self.assertEqual([stage["stage"] for stage in latest["stages"]], ["rank", "compose", "audit"])
        self.assertEqual(latest["stages"][0]["input_tokens"], 1000)
        self.assertEqual(latest["stages"][0]["billing_status"], "charged")
        self.assertNotIn(KEY, json.dumps(latest))
        self.assertNotIn("request_id", latest["stages"][0])
        for score in (True, float("nan"), float("inf"), -0.1, 100.1):
            with self.subTest(score=score):
                changed = copy.deepcopy(result)
                changed["preview_posts"][0]["quality_score"] = score
                self.assertIsNone(PREVIEW.public_preview(changed))

    def test_saved_preview_media_keeps_public_cited_links_without_private_metadata(self):
        result = self.run_batch(max_posts=2)
        post = result["preview_posts"][0]
        post["quality_score"] = 70  # Public display must not impose a second review threshold.
        source = next(item["url"] for item in result["news_sources"] if item["id"] in post["source_ids"])
        asset = "https://cdn.example.org/source-photo.jpg"
        post["media"] = [
            {"type": "image", "url": asset, "source_url": source, "private_receipt": "private metadata"},
            {"type": "video", "url": "https://cdn.example.org/unrelated.mp4", "source_url": "https://example.org/uncited"},
            {"type": "image", "url": "https://cdn.example.org/private.jpg?token=credential", "source_url": source},
            {"type": "image", "url": "javascript:alert(1)", "source_url": source},
        ]
        PREVIEW.save_report(self.root, result)
        latest = PREVIEW.latest_preview(self.root)
        self.assertEqual(latest["preview_posts"][0]["quality_score"], 70)
        self.assertEqual(latest["preview_posts"][0]["media"], [{"type": "image", "url": asset, "source_url": source}])
        self.assertNotIn("media", latest["preview_posts"][1])
        self.assertNotIn("claims", latest["preview_posts"][0])
        self.assertNotIn("private metadata", json.dumps(latest))
        self.assertNotIn("credential", json.dumps(latest))
        post["text"] = "正文没有附上来源链接时，不展示该来源的图片。"
        self.assertNotIn("media", PREVIEW.public_preview(result)["preview_posts"][0])

    def curated(self, name):
        url = "https://x.com/fixture" + name + "/status/fixture-original"
        summary = {"Atlas": "Atlas opened a documentation export option.",
                   "Beacon": "Beacon changed its video subtitle interface."}[name]
        return {"source": {"id": "manual-" + name.lower(), "kind": "manual", "enabled": True,
                           "url": url, "allowed_domains": ["x.com"], "publisher": "Fixture " + name,
                           "trust": .9, "primary": True,
                           "note": "Operator-read fictional original; author statements only."},
                "item": {"title": name + " fictional original commentary", "url": url,
                         "summary": summary, "published_at": iso(NOW - timedelta(hours=1))}}

    def test_two_curated_originals_merge_with_public_rss_without_publish_receipts_or_config_changes(self):
        self.cfg["ai"]["budget_limits_enabled"] = False
        self.cfg["collection"]["max_candidates"] = 3
        before = copy.deepcopy(self.cfg)
        rss = b"<rss><channel>" + b"".join(
            feed(title="Coral fictional announcement " + str(index),
                 summary="Coral released an interactive demo scene.", suffix="-Coral-" + str(index))
            .split(b"<channel>")[1].split(b"</channel>")[0] for index in range(5)
        ) + b"</channel></rss>"
        source = PublicRSS(rss)
        curated = [self.curated("Atlas"), self.curated("Beacon")]
        curated[0]["item"]["published_at"] = iso(NOW - timedelta(hours=6))
        curated[1]["item"]["published_at"] = iso(NOW - timedelta(hours=13))
        ai = BatchNewsAI()
        result = PREVIEW.run_preview(self.cfg, self.root, paid=True, source_http=source,
                                    ai_http=ai, clock=lambda: NOW, max_posts=3,
                                    curated_sources=curated)
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["qualified_posts"], 3)
        self.assertEqual(result["curated_sources_used"], 2)
        self.assertEqual(result["eligible_news_items"], 3)
        self.assertEqual({source["source"] for source in result["news_sources"]},
                         {"manual-atlas", "manual-beacon", "github-changelog"})
        self.assertEqual(result["max_age_hours"], 18)
        self.assertEqual(result["billable_requests_attempted"], 3)
        self.assertEqual(self.cfg, before)
        self.assertTrue(all("github.blog" in url for url, _ in source.calls))
        db = self.db()
        try:
            self.assertEqual(db.one("SELECT COUNT(*) AS n FROM preview_approvals")["n"], 0)
        finally:
            db.close()
        self.assertEqual(PREVIEW.public_preview(result)["curated_sources_used"], 2)
        with tempfile.TemporaryDirectory() as directory:
            single_root = Path(directory)
            save_key(KEY, single_root / ".env")
            single = PREVIEW.run_preview(self.cfg, single_root, paid=True,
                                        source_http=PublicRSS(b"<rss><channel></channel></rss>"),
                                        ai_http=BatchNewsAI(), clock=lambda: NOW, max_posts=1,
                                        curated_sources=[self.curated("Atlas")])
            self.assertEqual(single["qualified_posts"], 1, single)
            db = Database("sqlite:///" + str(single_root / "reports/ai-cost-tests.db"))
            try:
                self.assertEqual(db.one("SELECT COUNT(*) AS n FROM preview_approvals")["n"], 0)
            finally:
                db.close()

    def test_invalid_private_sensitive_and_stale_curated_context_stops_before_all_io(self):
        original = self.curated("Atlas")
        bad_inputs = []
        for field, value in (("url", "https://127.0.0.1/private"), ("summary", SUMMARY + KEY),
                             ("summary", SUMMARY + " political statement"),
                             ("published_at", iso(NOW - timedelta(hours=19)))):
            entry = copy.deepcopy(original)
            entry["item"][field] = value
            if field == "url":
                entry["source"]["url"] = value
                entry["source"]["allowed_domains"] = ["127.0.0.1"]
            bad_inputs.append([entry])
        entry = copy.deepcopy(original)
        entry["source"]["token_env"] = "PRIVATE_API_TOKEN"
        bad_inputs.extend([[entry], [original] * 11, {"source": original["source"]}])
        for curated in bad_inputs:
            with self.subTest(curated=curated), patch.object(PREVIEW, "read_key", side_effect=AssertionError("key")):
                source, ai = PublicRSS(), BatchNewsAI()
                with self.assertRaises(ValueError):
                    PREVIEW.run_preview(self.cfg, self.root, paid=True, source_http=source,
                                        ai_http=ai, clock=lambda: NOW, curated_sources=curated)
                self.assertEqual(source.calls, [])
                self.assertEqual(ai.calls, [])
                self.assertFalse((self.root / "reports").exists())


if __name__ == "__main__":
    unittest.main()
