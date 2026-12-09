"""Budget fitting/checkpoint recovery; fixture providers only, never real requests."""

import copy
import json
import os
import unittest
from datetime import timedelta
from unittest.mock import patch

import test_news_preview as FIXTURE
from xautoposter import news_preview as PREVIEW
from xautoposter.ai import BudgetExceeded, OpenAI
from xautoposter.collectors import Collector
from xautoposter.security import atomic_write
from xautoposter.util import iso


BODY, KEY, NOW = FIXTURE.BODY, FIXTURE.KEY, FIXTURE.NOW
NewsAI, PublicRSS = FIXTURE.NewsAI, FIXTURE.PublicRSS


class PreviewRecoveryTests(unittest.TestCase):
    def setUp(self):
        FIXTURE.NewsPreviewTests.setUp(self)
        # Historical spend/recovery scenarios keep a fixed compact editorial fixture.
        self.cfg["ai"]["stage_output_tokens"] = {"rank": 1800, "compose": 3600, "audit": 2000}
        self.cfg["editorial"].update(topics=["Developer tools"], audience="General readers",
                                     persona="Grounded commentary", positioning="Tooling changes",
                                     content_lines=["Developer tools"], style=["Natural grounded commentary"],
                                     style_examples=["A grounded opinion with a clear source."],
                                     thread_note="Standalone fixture posts")
        # A fixed trusted-context byte size makes historical budget boundaries reproducible;
        # prompt wording and editorial exclusions are independently covered in test_editorial.
        brief = "Nonpolitical fictional commentary. Use supplied evidence; never invent facts or experiences."
        self.editorial_brief = patch("xautoposter.ai.editorial_instruction", return_value=brief.ljust(4096))
        self.editorial_brief.start()
        self.addCleanup(self.editorial_brief.stop)
        # These cases replay historical dollar thresholds, not model behavior.
        # Keep the stage prose size fixed as well as the editorial brief; retain
        # real schemas, source/history payloads, UTF-8 accounting and reservations.
        actual_call = OpenAI.call
        def stable_stage_fixture(client, stage, instruction, data, schema, now):
            self.assertIsInstance(instruction, str)
            stable = "Fictional historical request. Use only its supplied JSON evidence."
            return actual_call(client, stage, stable.ljust(2048), data, schema, now)
        stage_fixture = patch.object(OpenAI, "call", new=stable_stage_fixture)
        stage_fixture.start()
        self.addCleanup(stage_fixture.stop)

    tearDown = FIXTURE.NewsPreviewTests.tearDown
    run_sample = FIXTURE.NewsPreviewTests.run_sample
    db = FIXTURE.NewsPreviewTests.db

    def private_ledger(self):
        (self.root / "reports").mkdir(exist_ok=True)
        atomic_write(self.root / "reports/ai-cost-tests.db", "")
        return self.db()

    def paused_audit(self):
        with patch.object(PREVIEW.OpenAI, "audit", side_effect=BudgetExceeded("budget")):
            result = self.run_sample()
        self.assertEqual(result["failure_stage"], "audit")
        return result

    def seed_legacy(self, cost=0.013284, baseline=0.048684, yesterday=False):
        directory = self.root / "reports"
        directory.mkdir(exist_ok=True)
        atomic_write(directory / "ai-cost-tests.db", "")
        db = self.db()
        db.execute("CREATE TABLE preview_batches(signature TEXT PRIMARY KEY,started_at TEXT NOT NULL,"
                   "status TEXT NOT NULL,report_json TEXT NOT NULL DEFAULT '{}')")
        news = PREVIEW.usable_news(Collector(PublicRSS(), self.cfg).collect(NOW), self.cfg, NOW)
        signature = PREVIEW.news_signature(news, self.cfg)
        start = NOW - timedelta(hours=14 if yesterday else 1)
        report = {"preview_version": "1.0.0", "status": "budget_or_lock_blocked", "failure_stage": "audit",
                  "unresolved_request_count": 0, "cost_or_reserved_upper_bound_usd": cost,
                  "billable_requests_attempted": 2, "qualified_posts": 0, "preview_posts": []}
        for amount, timestamp in ((baseline, start - timedelta(minutes=1)), (cost, start)):
            call = db.reserve_api("openai", "fixture", "gpt-6.1-sol", amount, timestamp)
            db.charge_api(call, amount, 0, 0, "charged")
        db.execute("INSERT INTO preview_batches VALUES(?,?,'budget_or_lock_blocked',?)",
                   (signature, iso(start), json.dumps(report)))
        db.close()
        return signature, report

    def test_recovery_audit_only_skips_confirmed_rank_and_compose(self):
        first = self.paused_audit()
        ai = NewsAI()
        second = self.run_sample(ai=ai)
        self.assertEqual(second["status"], "completed", second)
        self.assertEqual(second["resumed_from_stage"], "audit")
        self.assertEqual(second["billable_requests_attempted"], 1)
        self.assertEqual(second["maximum_billable_calls"], 1)
        self.assertEqual([r["stage"] for r in second["stages"]], ["audit"])
        self.assertAlmostEqual(second["batch_cost_total_usd"], first["cost_or_reserved_upper_bound_usd"] + 0.0032)
        self.assertEqual(second["qualified_posts"], 1)

    def test_recovery_compose_checkpoint_skips_confirmed_rank(self):
        with patch.object(PREVIEW.OpenAI, "compose", side_effect=BudgetExceeded("budget")):
            first = self.run_sample()
        self.assertEqual(first["saved_next_stage"], "compose")
        second = self.run_sample()
        self.assertEqual(second["resumed_from_stage"], "compose")
        self.assertEqual([r["stage"] for r in second["stages"]], ["compose", "audit"])
        self.assertEqual(second["qualified_posts"], 1)

    def test_recovery_private_draft_not_in_json_or_text_before_audit(self):
        first = self.paused_audit()
        PREVIEW.save_report(self.root, first)
        self.assertNotIn(BODY, (self.root / "reports/news-preview.json").read_text())
        self.assertNotIn(BODY, (self.root / "reports/news-preview.txt").read_text())
        db = self.db()
        self.assertIn(BODY, db.one("SELECT checkpoint_json FROM preview_batches")["checkpoint_json"])
        db.close()
        if os.name != "nt":
            self.assertEqual((self.root / "reports/ai-cost-tests.db").stat().st_mode & 0o777, 0o600)

    def test_recovery_zero_new_requests_preserves_checkpoint_and_prior_cost(self):
        first = self.paused_audit()
        with patch.object(PREVIEW.OpenAI, "audit", side_effect=BudgetExceeded("budget")):
            second = self.run_sample()
        self.assertEqual(second["billable_requests_attempted"], 0)
        self.assertEqual(second["saved_next_stage"], "audit")
        self.assertEqual(second["batch_cost_total_usd"], first["cost_or_reserved_upper_bound_usd"])
        self.assertEqual(self.run_sample()["resumed_from_stage"], "audit")

    def test_recovery_unknown_audit_request_still_blocks_every_subsequent_test(self):
        self.paused_audit()
        second = self.run_sample(ai=NewsAI(fail="audit"))
        self.assertEqual(second["unresolved_request_count"], 1)
        ai = NewsAI()
        result = PREVIEW.run_preview(self.cfg, self.root, paid=True, source_http=PublicRSS(), ai_http=ai,
                                    clock=lambda: NOW, restart_confirmed_legacy=True)
        self.assertEqual(result["status"], "unresolved_previous_test")
        self.assertEqual(ai.calls, [])

    def test_recovery_rechecks_stale_sources_before_reading_key(self):
        self.paused_audit()
        with patch.object(PREVIEW, "read_key", side_effect=AssertionError("key read")):
            second = self.run_sample(clock=lambda: NOW + timedelta(hours=18))
        self.assertEqual(second["status"], "no_recent_news")
        self.assertEqual(second["billable_requests_attempted"], 0)

    def test_recovery_revalidates_draft_body_in_checkpoint(self):
        self.paused_audit()
        db = self.db()
        state = json.loads(db.one("SELECT checkpoint_json FROM preview_batches")["checkpoint_json"])
        state["valid"][0]["body"] = BODY + " 2027 次。"
        db.execute("UPDATE preview_batches SET checkpoint_json=?", (json.dumps(state),))
        db.close()
        second = self.run_sample()
        self.assertEqual(second["status"], "no_valid_drafts")
        self.assertEqual(second["billable_requests_attempted"], 0)
        self.assertEqual(second["preview_posts"], [])

    def test_recovery_invalid_checkpoint_blocks_before_credentials(self):
        self.paused_audit()
        db = self.db()
        db.execute("UPDATE preview_batches SET checkpoint_json=?", (json.dumps({"next_stage": "audit"}),))
        db.close()
        with patch.object(PREVIEW, "read_key", side_effect=AssertionError("key read")):
            second = self.run_sample()
        self.assertEqual(second["status"], "preview_failed")
        self.assertFalse(second["credentials_read"])

    def test_recovery_legacy_budget_stop_requires_explicit_restart(self):
        self.seed_legacy()
        with patch.object(PREVIEW, "read_key", side_effect=AssertionError("key read")):
            result = self.run_sample()
        self.assertEqual(result["status"], "legacy_preview_incomplete")
        self.assertEqual(result["billable_requests_attempted"], 0)

    def test_recovery_legacy_restart_archives_old_bill_and_never_resets_budget(self):
        # Leave room for the real style-summary/schema bytes within the same
        # unchanged cap; this case tests bill carryover, not the cutoff itself.
        baseline = 0.046
        signature, old = self.seed_legacy(baseline=baseline)
        result = PREVIEW.run_preview(self.cfg, self.root, paid=True, source_http=PublicRSS(), ai_http=NewsAI(),
                                    clock=lambda: NOW, restart_confirmed_legacy=True)
        self.assertEqual(result["status"], "completed", result)
        self.assertTrue(result["legacy_restart"])
        self.assertAlmostEqual(result["batch_cost_total_usd"], old["cost_or_reserved_upper_bound_usd"] + 0.0096)
        db = self.db()
        archived = db.one("SELECT report_json FROM preview_legacy_reports WHERE signature=?", (signature,))
        self.assertEqual(json.loads(archived["report_json"]), old)
        self.assertAlmostEqual(db.api_total("openai", NOW.replace(hour=0))["cost"],
                               baseline + old["cost_or_reserved_upper_bound_usd"] + 0.0096)
        db.close()
        self.assertEqual(self.run_sample()["status"], "already_previewed")

    def test_recovery_run_cap_keeps_original_cost_across_utc_day_reset(self):
        self.seed_legacy(cost=0.099, baseline=0, yesterday=True)
        result = PREVIEW.run_preview(self.cfg, self.root, paid=True, source_http=PublicRSS(), ai_http=NewsAI(),
                                    clock=lambda: NOW, restart_confirmed_legacy=True)
        self.assertEqual(result["status"], "budget_or_lock_blocked")
        self.assertEqual(result["billable_requests_attempted"], 0)
        self.assertAlmostEqual(result["batch_cost_total_usd"], 0.099)

    def test_recovery_zero_request_legacy_stop_keeps_explicit_restart_available(self):
        signature, old = self.seed_legacy(cost=0.099, baseline=0)
        result = PREVIEW.run_preview(self.cfg, self.root, paid=True, source_http=PublicRSS(), ai_http=NewsAI(),
                                    clock=lambda: NOW, restart_confirmed_legacy=True)
        self.assertEqual(result["status"], "budget_or_lock_blocked")
        self.assertEqual(result["billable_requests_attempted"], 0)
        db = self.db()
        self.assertEqual(json.loads(db.one("SELECT report_json FROM preview_batches WHERE signature=?",
                                          (signature,))["report_json"]), old)
        self.assertAlmostEqual(db.api_total("openai", NOW.replace(hour=0))["cost"], 0.099)
        db.close()
        self.assertEqual(self.run_sample()["status"], "legacy_preview_incomplete")

    def test_recovery_observed_rank_compose_usage_and_hypothetical_audit_fixture(self):
        # User-observed rank/compose token counts; audit and all content/network are fixtures.
        self.seed_legacy()
        ai = NewsAI()
        original = ai.json
        counts = {"rank": (1889, 135), "compose": (2083, 399), "audit": (2100, 180)}
        def measured_usage_fixture(url, **kwargs):
            response, headers = original(url, **kwargs)
            payload = kwargs.get("payload", {})
            stage = payload.get("text", {}).get("format", {}).get("name")
            if stage in counts:
                inputs, outputs = counts[stage]
                self.assertGreaterEqual(payload["max_output_tokens"], outputs)
                response["usage"]["input_tokens"] = inputs
                response["usage"]["output_tokens"] = outputs
            return response, headers
        ai.json = measured_usage_fixture
        # This historical usage fixture exercises reservation fitting and checkpoint recovery,
        # not evolving rank/compose/audit prose. Keep those trusted stage instructions at a
        # fixed ASCII byte size and its historical request schema (before the
        # optional lexical structure summaries), while retaining actual evidence, output schemas, UTF-8 bound,
        # reservation algorithm and measured response usage for both runs.
        actual_call = OpenAI.call
        def historical_instruction_fixture(client, stage, instruction, data, schema, now):
            self.assertIn(stage, counts)
            self.assertIsInstance(instruction, str)
            stable_instruction = "Fictional historical request. Use only its supplied JSON evidence."
            historical_data = {key: value for key, value in data.items()
                               if key not in ("structure_context", "draft_structures")}
            return actual_call(client, stage, stable_instruction.ljust(2048), historical_data, schema, now)
        historical_instruction = patch.object(OpenAI, "call", new=historical_instruction_fixture)
        historical_instruction.start()
        self.addCleanup(historical_instruction.stop)
        result = PREVIEW.run_preview(self.cfg, self.root, paid=True, source_http=PublicRSS(), ai_http=ai,
                                    clock=lambda: NOW, restart_confirmed_legacy=True)
        self.assertEqual(result["status"], "budget_or_lock_blocked", result)
        self.assertEqual(result["saved_next_stage"], "audit")
        self.assertAlmostEqual(result["cost_or_reserved_upper_bound_usd"], 0.013284)
        for stage in result["request_budgets"][:-1]:
            self.assertLessEqual(stage["required_reservation_usd"], stage["available_usd"])
        self.assertEqual(result["request_budgets"][-1]["effective_max_output_tokens"], 256)
        # Next UTC day: this fixture source is still <18h old; no rank/compose repeat.
        ai.calls.clear()
        next_day = NOW.replace(hour=0) + timedelta(days=1)
        resumed = PREVIEW.run_preview(self.cfg, self.root, paid=True, source_http=PublicRSS(), ai_http=ai,
                                     clock=lambda: next_day, restart_confirmed_legacy=True)
        self.assertEqual(resumed["status"], "completed", resumed)
        self.assertEqual(resumed["billable_requests_attempted"], 1)
        self.assertEqual(resumed["resumed_from_stage"], "audit")
        self.assertAlmostEqual(resumed["cost_or_reserved_upper_bound_usd"], 0.006)
        db = self.db()
        self.assertAlmostEqual(db.api_total("openai", NOW.replace(day=1, hour=0))["cost"], 0.081252)
        db.close()

    def test_recovery_completed_batch_cannot_be_restarted_by_legacy_flag(self):
        self.run_sample()
        ai = NewsAI()
        result = PREVIEW.run_preview(self.cfg, self.root, paid=True, source_http=PublicRSS(), ai_http=ai,
                                    clock=lambda: NOW, restart_confirmed_legacy=True)
        self.assertEqual(result["status"], "already_previewed")
        self.assertEqual(ai.calls, [])

    def test_recovery_budget_detail_reports_exact_stage_and_required_reserve(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["ai"].update(daily_budget_usd=0.0001, monthly_budget_usd=0.0001)
        result = self.run_sample(cfg=cfg)
        self.assertEqual(result["budget_block_reason"], "budget")
        self.assertEqual(result["failure_stage"], "rank")
        self.assertFalse(result["request_budgets"][-1]["fits_conservative_budget"])
        self.assertGreater(result["budget_block_details"]["required_extra"], 0.0001)
        self.assertNotIn(KEY, json.dumps(result))

    def test_recovery_output_fitting_reduces_cap_within_available_budget(self):
        db = self.private_ledger()
        call = db.reserve_api("openai", "previous", "gpt-6.1-sol", 0.12, NOW)
        db.charge_api(call, 0.12, 0, 0, "charged")
        cfg = copy.deepcopy(self.cfg)
        cfg["ai"].update(daily_budget_usd=0.15, monthly_budget_usd=0.30)
        client = OpenAI(KEY, NewsAI(), db, cfg, clock=lambda: NOW, output_floors={"rank": 256})
        client.rank(PREVIEW.usable_news(Collector(PublicRSS(), self.cfg).collect(NOW), self.cfg, NOW), [], NOW)
        budget = client.request_budgets[-1]
        self.assertTrue(budget["output_cap_reduced"])
        self.assertGreaterEqual(budget["effective_max_output_tokens"], 256)
        self.assertLess(budget["effective_max_output_tokens"], budget["configured_max_output_tokens"])
        self.assertLessEqual(budget["required_reservation_usd"], budget["available_usd"])
        db.close()

    def test_recovery_production_output_caps_are_unchanged_without_opt_in(self):
        db = self.private_ledger()
        client = OpenAI(KEY, NewsAI(), db, self.cfg, clock=lambda: NOW)
        client.rank(PREVIEW.usable_news(Collector(PublicRSS(), self.cfg).collect(NOW), self.cfg, NOW), [], NOW)
        self.assertFalse(client.request_budgets[-1]["output_cap_reduced"])
        self.assertEqual(client.request_budgets[-1]["effective_max_output_tokens"], 1800)
        db.close()

    def test_recovery_audit_has_complete_evidence_and_one_copy_of_public_text(self):
        ai = NewsAI()
        result = self.run_sample(ai=ai)
        payload = json.loads(ai.calls[-1][1]["payload"]["input"][0]["content"])
        post = payload["posts"][0]
        self.assertEqual(set(post), {"key", "content_type", "text", "claims", "news"})
        self.assertEqual(post["text"], result["preview_posts"][0]["text"])
        self.assertIn(post["claims"][0]["quote"], post["news"][0]["summary"])
        self.assertNotIn("value_score", post)
        self.assertNotIn("body", post)

    def test_recovery_secret_in_claim_is_rejected_before_checkpoint(self):
        ai = NewsAI()
        original = ai.json
        def with_secret(url, **kwargs):
            result, headers = original(url, **kwargs)
            if kwargs.get("payload", {}).get("text", {}).get("format", {}).get("name") == "compose":
                value = json.loads(result["output"][0]["content"][0]["text"])
                value["posts"][0]["claims"][0]["statement"] = KEY
                result["output"][0]["content"][0]["text"] = json.dumps(value)
            return result, headers
        ai.json = with_secret
        result = self.run_sample(ai=ai)
        self.assertEqual(result["status"], "no_valid_drafts")
        self.assertEqual(result["billable_requests_attempted"], 2)
        db = self.db()
        self.assertNotIn(KEY, db.one("SELECT checkpoint_json FROM preview_batches")["checkpoint_json"])
        db.close()
