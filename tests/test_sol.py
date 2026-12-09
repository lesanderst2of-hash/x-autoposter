"""GPT-6.1 Sol migration and spend regressions; zero real provider calls."""

import copy
import json
import unittest

from test_system import Base, NOW, NoNetwork, StubHTTP
from xautoposter.ai import BudgetExceeded, ContentResponseError, InputLimitExceeded, OpenAI, usage_cost
from xautoposter.config import load, validate
from xautoposter.models import MODEL_PROFILES, select_model
from xautoposter.planning import estimate, profile_config
from xautoposter.cost_testing import LimitedLedger
from xautoposter.transport import RemoteError


def response(details=None, outputs=200):
    usage = {"input_tokens": 1000, "output_tokens": outputs}
    if details is not None:
        usage["input_tokens_details"] = details
    usage["output_tokens_details"] = {"reasoning_tokens": 150}
    return {
        "status": "completed",
        "usage": usage,
        "output": [
            {"type": "message", "content": [{"type": "output_text", "text": '{"clusters":[]}'}]}
        ],
    }


class SolProviderTests(Base):
    def test_payload_uses_exact_model_standard_tier_and_configured_reasoning(self):
        http = StubHTTP([response({"cached_tokens": 0, "cache_write_tokens": 0})])
        self.assertEqual(OpenAI("test-key", http, self.db, self.cfg).rank([], [], NOW), [])
        payload = http.calls[0][1]["payload"]
        self.assertEqual(payload["model"], "gpt-6.1-sol")
        self.assertEqual(payload["service_tier"], "default")
        self.assertEqual(payload["reasoning"], {"effort": self.cfg["ai"]["reasoning_effort"]})
        self.assertEqual(payload["prompt_cache_options"], {"mode": "explicit"})
        self.assertTrue(payload["text"]["format"]["strict"])
        self.assertFalse(payload["store"])
        self.assertNotIn("temperature", payload)
        self.assertNotIn("tools", payload)
        self.assertNotIn("prompt_cache_breakpoint", str(payload))
        self.assertAlmostEqual(self.db.api_total("openai", NOW)["cost"], 0.004)

    def test_cache_read_write_and_reasoning_charge_once(self):
        http = StubHTTP([response({"cached_tokens": 400, "cache_write_tokens": 300})])
        OpenAI("test-key", http, self.db, self.cfg).rank([], [], NOW)
        # 300 ordinary*2 + 400 cached*.1 + 300 writes*2.5 + 200 total output*10.
        self.assertAlmostEqual(self.db.api_total("openai", NOW)["cost"], 0.00339)
        self.assertEqual(self.db.one("SELECT result FROM api_usage")["result"], "charged")

    def test_missing_cache_counters_use_upper_bound(self):
        OpenAI("test-key", StubHTTP([response()]), self.db, self.cfg).rank([], [], NOW)
        self.assertAlmostEqual(self.db.api_total("openai", NOW)["cost"], 0.0045)
        self.assertEqual(
            self.db.one("SELECT result FROM api_usage")["result"], "charged_upper_bound"
        )

    def test_bad_cache_counters_retain_reservation(self):
        # Four deliberately unresolved requests must all reach usage validation.
        self.cfg["ai"]["daily_budget_usd"] = 1.0
        for details in (
            {"cached_tokens": -1, "cache_write_tokens": 0},
            {"cached_tokens": True, "cache_write_tokens": 0},
            {"cached_tokens": 800, "cache_write_tokens": 300},
            {"cached_tokens": 0, "cache_write_tokens": "300"},
        ):
            with self.subTest(details=details), self.assertRaises(ContentResponseError):
                OpenAI("test-key", StubHTTP([response(details)]), self.db, self.cfg).rank(
                    [], [], NOW
                )
        self.assertEqual(
            self.db.one("SELECT COUNT(*) AS n FROM api_usage WHERE result='reserved'")["n"], 4
        )

    def test_large_input_blocked_before_reservation_and_transport(self):
        self.cfg["ai"]["max_input_tokens_bound"] = 5000
        with self.assertRaises(InputLimitExceeded):
            OpenAI("test-key", NoNetwork(), self.db, self.cfg).rank(
                [{"summary": "中" * 5000}], [], NOW
            )
        self.assertEqual(self.db.api_total("openai", NOW)["calls"], 0)

    def test_unknown_delivery_reservation_uses_cache_write_upper_rate(self):
        from xautoposter.transport import RemoteError

        http = StubHTTP([RemoteError("timeout")])
        with self.assertRaises(RemoteError):
            OpenAI("test-key", http, self.db, self.cfg).rank([], [], NOW)
        import json

        payload = http.calls[0][1]["payload"]
        expected = (
            (len(json.dumps(payload, ensure_ascii=False).encode()) + 1024) * 2.5
            + payload["max_output_tokens"] * 10
        ) / 1_000_000
        self.assertAlmostEqual(self.db.api_total("openai", NOW)["cost"], expected)

    def test_legacy_model_does_not_receive_sol_only_options(self):
        cfg = select_model(self.cfg, "gpt-4.1-mini-2025-04-14")
        http = StubHTTP([response()])
        OpenAI("test-key", http, self.db, cfg).rank([], [], NOW)
        payload = http.calls[0][1]["payload"]
        self.assertNotIn("reasoning", payload)
        self.assertNotIn("prompt_cache_options", payload)
        self.assertAlmostEqual(self.db.api_total("openai", NOW)["cost"], 0.00072)


class UnlimitedBudgetTests(Base):
    def setUp(self):
        super().setUp()
        self.cfg["ai"].update(budget_limits_enabled=False, daily_budget_usd=0.000001,
                              monthly_budget_usd=0.000001, stage_output_tokens={"rank": 2400})

    def test_disabled_amount_caps_preserve_full_output_and_charge_persistent_usage(self):
        old = self.db.reserve_api("openai", "previous", "gpt-6.1-sol", 2.0, NOW)
        self.db.charge_api(old, 2.0, 30, 10, "charged")
        http = StubHTTP([response({"cached_tokens": 0, "cache_write_tokens": 0})])
        client = OpenAI("test-key", http, self.db, self.cfg, output_floors={"rank": 256})
        self.assertEqual(client.rank([], [], NOW), [])
        self.assertEqual(http.calls[0][1]["payload"]["max_output_tokens"], 2400)
        self.assertAlmostEqual(self.db.api_total("openai", NOW)["cost"], 2.004)
        self.assertEqual(self.db.api_total("openai", NOW)["calls"], 2)
        self.assertEqual(self.db.one("SELECT result FROM api_usage WHERE id=?", (old,))["result"], "charged")
        budget = client.request_budgets[-1]
        self.assertFalse(budget["budget_limits_enabled"])
        self.assertIsNone(budget["available_usd"])
        self.assertIsNone(budget["fits_conservative_budget"])
        self.assertEqual(budget["balances"], [])
        self.assertFalse(budget["output_cap_reduced"])
        self.assertGreater(budget["required_reservation_usd"], 0)

    def test_omitted_switch_still_enforces_existing_amount_caps(self):
        del self.cfg["ai"]["budget_limits_enabled"]
        with self.assertRaises(BudgetExceeded) as blocked:
            OpenAI("test-key", NoNetwork(), self.db, self.cfg).rank([], [], NOW)
        self.assertEqual(blocked.exception.reason, "budget")
        self.assertEqual(self.db.api_total("openai", NOW)["calls"], 0)

    def test_shared_unlimited_ledger_has_no_run_cap_and_still_records_issued_id(self):
        call = self.db.reserve_api("openai", "previous", "gpt-6.1-sol", 3.0, NOW)
        self.db.charge_api(call, 3.0, 1, 1, "charged")
        issued = set()
        ledger = LimitedLedger(self.db, NOW, issued, budget_limits_enabled=False)
        self.assertEqual(ledger.reservation_limits([]), [])
        OpenAI("test-key", StubHTTP([response()]), ledger, self.cfg).rank([], [], NOW)
        self.assertEqual(len(issued), 1)
        self.assertGreater(self.db.api_total("openai", NOW)["cost"], 3.0)

    def test_shared_ledger_defaults_to_run_cap(self):
        self.cfg["ai"].update(budget_limits_enabled=True, daily_budget_usd=5, monthly_budget_usd=10)
        call = self.db.reserve_api("openai", "previous", "gpt-6.1-sol", 0.1, NOW)
        self.db.charge_api(call, 0.1, 1, 1, "charged")
        issued = set()
        ledger = LimitedLedger(self.db, NOW, issued)
        with self.assertRaises(BudgetExceeded):
            OpenAI("test-key", NoNetwork(), ledger, self.cfg).rank([], [], NOW)
        self.assertEqual(issued, set())

    def test_disabled_amount_caps_keep_timeout_reservation_and_single_call(self):
        http = StubHTTP([RemoteError("timeout")])
        with self.assertRaises(RemoteError):
            OpenAI("test-key", http, self.db, self.cfg).rank([], [], NOW)
        self.assertEqual(len(http.calls), 1)
        row = self.db.one("SELECT effective_usd,result FROM api_usage")
        self.assertEqual(row["result"], "reserved")
        self.assertGreater(row["effective_usd"], 0)

    def test_disabled_amount_caps_keep_429_cooldown(self):
        http = StubHTTP([RemoteError("rate limit", 429, retry_after=3600)])
        with self.assertRaises(RemoteError):
            OpenAI("test-key", http, self.db, self.cfg).rank([], [], NOW)
        self.assertEqual(self.db.one("SELECT result FROM api_usage")["result"], "rejected")
        self.assertEqual(self.db.api_total("openai", NOW)["cost"], 0)
        with self.assertRaises(BudgetExceeded) as blocked:
            OpenAI("test-key", NoNetwork(), self.db, self.cfg).rank([], [], NOW)
        self.assertEqual(blocked.exception.reason, "cooldown")
        self.assertEqual(self.db.api_total("openai", NOW)["calls"], 1)

    def test_disabled_amount_caps_keep_context_guard_before_reservation(self):
        self.cfg["ai"]["max_input_tokens_bound"] = 5000
        with self.assertRaises(InputLimitExceeded):
            OpenAI("test-key", NoNetwork(), self.db, self.cfg).rank([{"summary": "中" * 5000}], [], NOW)
        self.assertEqual(self.db.api_total("openai", NOW)["calls"], 0)

    def test_disabled_amount_caps_keep_invalid_usage_reservation(self):
        result = response({"cached_tokens": -1, "cache_write_tokens": 0})
        with self.assertRaises(ContentResponseError):
            OpenAI("test-key", StubHTTP([result]), self.db, self.cfg).rank([], [], NOW)
        self.assertEqual(self.db.one("SELECT result FROM api_usage")["result"], "reserved")
        self.assertGreater(self.db.api_total("openai", NOW)["cost"], 0)


class SolConfigTests(unittest.TestCase):
    def test_configuration_selects_model_without_raising_budgets(self):
        cfg = load()
        self.assertEqual(cfg["ai"]["model"], "gpt-6.1-sol")
        self.assertEqual(cfg["ai"]["monthly_budget_usd"], 4.5)
        self.assertEqual(cfg["ai"]["daily_budget_usd"], 0.15)
        self.assertTrue(cfg["sources"])
        self.assertTrue(cfg["editorial"]["topics"])
        self.assertTrue(cfg["editorial"]["content_policy"]["exclude_china_politics"])
        validate(select_model(cfg, "gpt-4.1-mini-2025-04-14"))
        validate(select_model(cfg, "gpt-6.1-sol"))

    def test_incorrect_model_rates_tiers_efforts_and_bounds_are_rejected(self):
        for key, value in (
            ("model", "gpt6.1sol"),
            ("input_usd_per_million", 0.4),
            ("cache_write_usd_per_million", 2),
            ("cached_input_usd_per_million", 0),
            ("service_tier", "auto"),
            ("service_tier", "ultrafast"),
            ("reasoning_effort", "none"),
            ("reasoning_effort", "minimal"),
            ("prompt_cache_mode", "disabled"),
            ("max_input_tokens_bound", 272001),
            ("max_output_tokens", 1),
        ):
            cfg = copy.deepcopy(load())
            cfg["ai"][key] = value
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                validate(cfg)

    def test_all_documented_sol_efforts_remain_configurable(self):
        for effort in ("low", "medium", "high", "xhigh", "max"):
            cfg = load()
            cfg["ai"]["reasoning_effort"] = effort
            validate(cfg)

    def test_sol_plan_exposes_cost_over_budget(self):
        cfg = load()
        cfg["ai"]["budget_limits_enabled"] = True
        four = estimate(profile_config(cfg, "four_runs"))
        six = estimate(profile_config(cfg, "six_runs"))
        self.assertEqual(four["ai_cost_estimate_usd"], 12)
        self.assertEqual(six["ai_cost_estimate_usd"], 18)
        self.assertEqual(four["ai_cache_write_upper_estimate_usd"], 13.8)
        self.assertEqual(six["ai_cache_write_upper_estimate_usd"], 20.7)
        self.assertTrue(any("预算" in warning for warning in four["warnings"]))
        self.assertEqual(four["billable_calls"], 0)

    def test_unlimited_plan_keeps_estimates_but_no_effective_cap_or_money_warning(self):
        cfg = load()
        cfg["ai"].update(budget_limits_enabled=False, daily_budget_usd=0.0001, monthly_budget_usd=0.0001)
        for profile in ("four_runs", "six_runs"):
            with self.subTest(profile=profile):
                plan = estimate(profile_config(cfg, profile))
                self.assertFalse(plan["ai_budget_limits_enabled"])
                self.assertIsNone(plan["ai_monthly_cap_usd"])
                self.assertGreater(plan["ai_cost_estimate_usd"], cfg["ai"]["monthly_budget_usd"])
                self.assertFalse(any("预算" in warning for warning in plan["warnings"]))
                self.assertEqual(plan["network_calls"], 0)
                self.assertEqual(plan["billable_calls"], 0)
                self.assertIsNone(json.loads(json.dumps(plan))["ai_monthly_cap_usd"])

    def test_usage_is_total_output_not_visible_text_length(self):
        cost, _, outputs, _ = usage_cost(
            response({"cached_tokens": 0, "cache_write_tokens": 0}, outputs=1500)["usage"],
            MODEL_PROFILES["gpt-6.1-sol"],
            "gpt-6.1-sol",
        )
        self.assertEqual(outputs, 1500)
        self.assertAlmostEqual(cost, 0.017)
