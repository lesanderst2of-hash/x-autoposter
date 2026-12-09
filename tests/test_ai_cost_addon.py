"""Cost addon: simulated responses only, no issued credentials or provider calls."""

import copy
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from xautoposter.ai_connection import save_key
from xautoposter.config import load
from xautoposter.database import Database
from xautoposter.demo import FixtureAI
from xautoposter.security import local_file_lock
from xautoposter.transport import RemoteError
from xautoposter.util import now_utc

SPEC = importlib.util.spec_from_file_location("ai_cost_addon", Path(__file__).resolve().parents[1] / "ai-cost-test.py")
COST = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(COST)
KEY = "sk-proj-" + "notissued" * 4


class FixtureHTTP:
    def __init__(self, fail=None, missing_usage=None, rejected_audit=False, missing_cache=False,
                 duplicate_reviews=False, missing_tier=False):
        self.calls, self.fail, self.missing_usage = [], fail, missing_usage
        self.rejected_audit, self.missing_cache = rejected_audit, missing_cache
        self.duplicate_reviews, self.missing_tier = duplicate_reviews, missing_tier
        self.fixture = FixtureAI()

    def json(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if "/models/" in url:
            return {"id": "gpt-6.1-sol", "object": "model"}, {}
        payload = kwargs["payload"]
        stage = payload["text"]["format"]["name"]
        if self.fail == stage:
            raise RemoteError("fixture request failure", 0)
        data = json.loads(payload["input"][0]["content"])
        now = now_utc()
        if stage == "rank":
            unique = {n["summary"]: n for n in reversed(data["news"])}
            value = {"clusters": self.fixture.rank(list(unique.values()), [], now)}
        elif stage == "compose":
            value = {"posts": self.fixture.compose(data["clusters"], now)}
        else:
            reviews = self.fixture.audit(data["posts"], [], now)
            if self.rejected_audit:
                for review in reviews:
                    review["all_facts_supported"] = False
            if self.duplicate_reviews:
                reviews.extend(copy.deepcopy(reviews))
            value = {"reviews": reviews}
        usage = {"input_tokens": 1000, "output_tokens": 150,
                 "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
                 "output_tokens_details": {"reasoning_tokens": 50}}
        if self.missing_cache:
            usage["input_tokens_details"] = {}
        if self.missing_usage == stage:
            usage = None
        result = {"status": "completed", "usage": usage,
                  "output": [{"type": "message", "content": [{"type": "output_text",
                              "text": json.dumps(value)}]}]}
        if not self.missing_tier:
            result["service_tier"] = "default"
        return result, {}


class CostTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.cfg = load()
        self.cfg["ai"]["budget_limits_enabled"] = True
        # Metering fixtures use a fixed output envelope, independent of account prose settings.
        self.cfg["ai"]["stage_output_tokens"] = {"rank": 1000, "compose": 1000, "audit": 1000}
        self.now = now_utc()
        self.env = patch.dict(os.environ, {}, clear=True)
        self.env.start()
        save_key(KEY, self.root / ".env")

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def run_sample(self, http=None, cfg=None):
        return COST.run_paid(cfg or self.cfg, self.root, http=http or FixtureHTTP(), clock=lambda: self.now)

    def test_offline_estimate_has_no_key_reads_or_network(self):
        with patch.object(COST, "read_key", side_effect=AssertionError("credential access")), \
                patch.object(COST, "openai_http", side_effect=AssertionError("network access")):
            result = COST.offline_estimate(self.cfg)
        self.assertEqual(result["real_api_calls"], 0)
        regular = result["cases"][1]
        self.assertEqual(regular["projections"][0]["ordinary_input_monthly_usd_optimized"], 9)
        self.assertEqual(regular["projections"][1]["ordinary_input_monthly_usd_all_runs_active"], 12)
        self.assertEqual(regular["projections"][1]["all_input_cache_write_monthly_upper_usd"], 13.8)

    def test_changed_days_frequency_and_max_batch_are_respected(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["schedule"].update(interval_hours=4, max_per_run=4)
        result = COST.offline_estimate(cfg, days=31, targets=(20,))
        self.assertEqual(result["scheduled_runs_per_day"], 6)
        self.assertEqual(result["cases"][1]["projections"][0]["monthly_target_posts"], 620)
        self.assertEqual(result["cases"][1]["projections"][0]["minimum_active_full_batches_per_day"], 5)

    def test_wrong_model_never_changes_config_or_calls_network(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["ai"]["model"] = "gpt-4.1-mini"
        http = FixtureHTTP()
        with self.assertRaises(ValueError):
            self.run_sample(http, cfg)
        self.assertEqual(http.calls, [])

    def test_three_stages_use_original_quality_checks_and_count_reasoning_once(self):
        http = FixtureHTTP()
        result = self.run_sample(http)
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["billable_requests_attempted"], 3)
        self.assertEqual(result["qualified_posts"], 5)
        self.assertAlmostEqual(result["cost_or_reserved_upper_bound_usd"], 0.0105)
        self.assertEqual(result["projection"]["output_tokens_per_batch_including_reasoning"], 450)
        self.assertEqual(result["projection"]["monthly_cost_all_runs_active_usd"], 1.26)
        for url, args in http.calls:
            self.assertTrue(url.startswith("https://api.openai.com/v1/"))
            self.assertEqual(args["attempts"], 1)
            if args.get("payload"):
                self.assertEqual(args["payload"]["model"], "gpt-6.1-sol")
                self.assertEqual(args["payload"]["service_tier"], "default")
                self.assertFalse(args["payload"]["store"])
                self.assertIn("CLOSED FICTIONAL BENCHMARK", args["payload"]["instructions"])

    def test_larger_envelope_still_stops_before_paid_request(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["ai"]["stage_output_tokens"] = {"rank": 1800, "compose": 3600, "audit": 2000}
        http = FixtureHTTP()
        result = self.run_sample(http, cfg)
        self.assertEqual(result["billable_requests_attempted"], 0)
        self.assertFalse(any(args.get("payload") for _, args in http.calls))

    def test_reports_never_include_keys_headers_or_post_text(self):
        result = self.run_sample()
        text = json.dumps(result)
        self.assertNotIn(KEY, text)
        self.assertNotIn("Authorization", text)
        self.assertNotIn("calibration archive", text)
        for field in ("public_posts_created", "source_network_requests"):
            self.assertEqual(result[field], 0)
        for field in ("buffer_accessed", "production_database_accessed", "config_changed", "credentials_written"):
            self.assertFalse(result[field])

    def test_config_and_credentials_are_unchanged(self):
        before_cfg, before_key = copy.deepcopy(self.cfg), (self.root / ".env").read_bytes()
        self.run_sample()
        self.assertEqual(self.cfg, before_cfg)
        self.assertEqual((self.root / ".env").read_bytes(), before_key)

    def test_missing_cache_details_use_conservative_upper_bound(self):
        result = self.run_sample(FixtureHTTP(missing_cache=True))
        self.assertTrue(result["projection"]["billing_is_upper_bound"])
        self.assertAlmostEqual(result["cost_or_reserved_upper_bound_usd"], 0.012)

    def test_zero_qualified_does_not_divide_by_zero_or_claim_monthly_cost(self):
        result = self.run_sample(FixtureHTTP(rejected_audit=True))
        self.assertEqual(result["qualified_posts"], 0)
        self.assertFalse(result["projection"]["usable_for_rough_projection"])
        self.assertNotIn("monthly_cost_all_runs_active_usd", result["projection"])

    def test_duplicate_audit_ids_are_rejected(self):
        result = self.run_sample(FixtureHTTP(duplicate_reviews=True))
        self.assertEqual(result["qualified_posts"], 0)

    def test_missing_tier_is_disclosed(self):
        result = self.run_sample(FixtureHTTP(missing_tier=True))
        self.assertTrue(any("confirm Standard" in w for w in result["projection"]["warnings"]))

    def test_timeout_stops_without_retry_and_blocks_next_invocation(self):
        http = FixtureHTTP(fail="compose")
        result = self.run_sample(http)
        self.assertEqual(result["status"], "test_failed")
        self.assertEqual(len(http.calls), 3)  # metadata GET, rank, compose
        self.assertEqual(result["unresolved_request_count"], 1)
        self.assertFalse(result["projection"]["usable_for_rough_projection"])
        next_http = FixtureHTTP()
        again = self.run_sample(next_http)
        self.assertEqual(again["status"], "unresolved_previous_test")
        self.assertEqual(again["prior_unresolved_request_count"], 1)
        self.assertEqual(next_http.calls, [])

    def test_missing_usage_preserves_reservation_and_blocks_next_invocation(self):
        result = self.run_sample(FixtureHTTP(missing_usage="compose"))
        self.assertEqual(result["status"], "response_unconfirmed")
        self.assertEqual(result["unresolved_request_count"], 1)
        self.assertEqual(self.run_sample()["status"], "unresolved_previous_test")

    def test_small_configured_budget_is_not_raised(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["ai"].update(daily_budget_usd=0.0001, monthly_budget_usd=0.0001)
        http = FixtureHTTP()
        result = self.run_sample(http, cfg)
        self.assertEqual(result["status"], "budget_or_lock_blocked")
        self.assertEqual(result["billable_requests_attempted"], 0)
        self.assertEqual(len(http.calls), 1)  # metadata only, no inference
        self.assertEqual(cfg["ai"]["monthly_budget_usd"], 0.0001)

    def test_unlimited_benchmark_ignores_all_money_caps_but_keeps_shared_charges(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["ai"].update(budget_limits_enabled=False, daily_budget_usd=0.0001, monthly_budget_usd=0.0001)
        first = self.run_sample(cfg=cfg)
        db = Database("sqlite:///" + str(self.root / "reports/ai-cost-tests.db"))
        call = db.reserve_api("openai", "earlier_test", "gpt-6.1-sol", 4.0, self.now)
        db.charge_api(call, 4.0, 1, 1, "charged")
        db.close()
        result = self.run_sample(cfg=cfg)
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["billable_requests_attempted"], 3)
        self.assertFalse(result["budget_limits_enabled"])
        self.assertIsNone(result["daily_test_cap_usd"])
        self.assertIsNone(result["monthly_test_cap_usd"])
        self.assertIsNone(result["single_test_cap_usd"])
        self.assertIsNone(result["projection"]["exceeds_existing_monthly_cap"])
        estimate = COST.offline_estimate(cfg)
        self.assertIsNone(estimate["existing_production_monthly_cap_usd"])
        self.assertIsNone(estimate["batch_cost_needed_for_all_runs_within_existing_cap_usd"])
        db = Database("sqlite:///" + str(self.root / "reports/ai-cost-tests.db"))
        month = self.now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        self.assertAlmostEqual(db.api_total("openai", month)["cost"],
                               first["cost_or_reserved_upper_bound_usd"] + 4.0 + result["cost_or_reserved_upper_bound_usd"])
        self.assertEqual(db.one("SELECT result FROM api_usage WHERE id=?", (call,))["result"], "charged")
        db.close()

    def test_existing_daily_spend_blocks_more_calls(self):
        self.run_sample()
        db = Database("sqlite:///" + str(self.root / "reports/ai-cost-tests.db"))
        call = db.reserve_api("openai", "earlier_test", "gpt-6.1-sol", 0.1, self.now)
        db.charge_api(call, 0.1, 0, 0, "charged")
        db.close()
        result = self.run_sample()
        self.assertEqual(result["status"], "budget_or_lock_blocked")
        self.assertEqual(result["billable_requests_attempted"], 0)

    def test_existing_monthly_spend_blocks_even_on_new_day(self):
        self.run_sample()
        db = Database("sqlite:///" + str(self.root / "reports/ai-cost-tests.db"))
        month = self.now.replace(day=1)
        call = db.reserve_api("openai", "earlier_test", "gpt-6.1-sol", 0.3, month)
        db.charge_api(call, 0.3, 0, 0, "charged")
        db.close()
        result = self.run_sample()
        self.assertEqual(result["status"], "budget_or_lock_blocked")

    def test_lock_contention_causes_no_credential_read_or_network(self):
        (self.root / "reports").mkdir()
        http = FixtureHTTP()
        with local_file_lock(self.root / "reports/ai-cost-tests.lock"), \
                patch.object(COST, "read_key", side_effect=AssertionError("credential access")):
            result = self.run_sample(http)
        self.assertEqual(result["status"], "budget_or_lock_blocked")
        self.assertEqual(http.calls, [])

    @unittest.skipIf(os.name == "nt", "POSIX permissions")
    def test_ledger_private_permissions(self):
        self.run_sample()
        self.assertEqual((self.root / "reports/ai-cost-tests.db").stat().st_mode & 0o777, 0o600)

    @unittest.skipIf(os.name == "nt", "POSIX symlink support")
    def test_symlink_reports_rejected_before_credentials(self):
        target = self.root / "linked"
        target.mkdir()
        (self.root / "reports").symlink_to(target)
        with patch.object(COST, "read_key", side_effect=AssertionError("credential access")):
            result = self.run_sample()
        self.assertEqual(result["status"], "test_failed")

    def test_inadequate_sample_yield_cannot_claim_20_per_day_feasible(self):
        result = self.run_sample()
        projection = COST.measured_projection(self.cfg, result["stages"], 4, 30, (15, 20), 0.01, True)
        self.assertEqual(projection["expected_daily_qualified_at_sample_yield"], 16)
        self.assertTrue(projection["targets"][0]["same_yield_schedule_capacity_sufficient"])
        self.assertFalse(projection["targets"][1]["same_yield_schedule_capacity_sufficient"])


if __name__ == "__main__":
    unittest.main()
