"""Saved input explanations never manufacture conversion evidence or allocation."""

import copy
from datetime import timedelta
import json
import unittest

from xautoposter.adaptive_runtime import (
    PublisherAnalyticsStore, latest_decision, refresh_decision, validate_input_diagnostics,
)
from xautoposter.adaptive_strategy import evaluate
from xautoposter.analytics import AnalyticsError, analyse, dated, packed, stamp
from xautoposter.content_categories import BASELINE_MIX
from xautoposter.database import Database
from tests.test_adaptive_strategy import ACCOUNT, NOW, report


class InputDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.publisher = Database("sqlite:///:memory:", initialize=True)
        self.addCleanup(self.publisher.close)
        self.store = PublisherAnalyticsStore(self.publisher)
        self.store.install_local()

    def seed(self, rows, *, provider="csv", account=ACCOUNT):
        for row in rows:
            self.store.register(
                local_id=row["post_id"], account_id=account, x_id=row["x_id"],
                identity_basis="owner_csv", text="离线合成指标样本。", content_type=row["content_type"],
                label_basis="editorial_category_v1", published_at=row["published_at"], now=NOW,
            )
            self.store.snapshot(row["post_id"], provider, row["observed_at"], row["source_updated_at"],
                                row["metrics"], x_id=row["x_id"])

    def test_other_provider_snapshots_are_counted_but_never_mixed_into_csv(self):
        rows = report(count=5)["rankings"][:24]
        self.seed(rows, provider="buffer")
        for row in rows[:2]:
            source = dated(row["source_updated_at"]) + timedelta(minutes=30)
            self.store.snapshot(row["post_id"], "buffer", source, source,
                                row["metrics"], x_id=row["x_id"])
        before = self.publisher.conn.total_changes
        result = refresh_decision(self.store, ACCOUNT, NOW)
        value = result["input_diagnostics"]
        self.assertEqual(value["status"], "other_provider_only")
        self.assertEqual(value["snapshot_counts"], {"buffer": 26, "csv": 0, "x_official": 0})
        self.assertEqual(value["post_counts"]["buffer"], 24)
        self.assertEqual(value["measured_posts"], 0)
        self.assertEqual(value["known_metric_posts"], dict.fromkeys(
            ("replies", "profile_clicks", "attributed_follows"), 0))
        self.assertEqual(result["content_mix"], BASELINE_MIX)
        self.assertIsNone(result["last_adjusted_at"])
        self.assertEqual(before, self.publisher.conn.total_changes)
        self.assertFalse(self.store.rows("SELECT * FROM analytics_operations"))
        self.assertFalse(self.publisher.rows("SELECT * FROM api_usage"))

    def test_buffer_missing_conversions_keeps_baseline_and_known_zero_is_known(self):
        rows = report(count=5)["rankings"]
        for row in rows:
            row["metrics"].update(replies=0, profile_clicks=None, attributed_follows=None)
        self.seed(rows, provider="buffer")
        result = refresh_decision(self.store, ACCOUNT, NOW, provider="buffer")
        value = result["input_diagnostics"]
        self.assertEqual(value["status"], "incomplete_conversion_metrics")
        self.assertEqual(value["measured_posts"], 25)
        self.assertEqual(value["comparable_posts"], 0)
        self.assertEqual(value["known_metric_posts"], {"replies": 25, "profile_clicks": 0,
                                                       "attributed_follows": 0})
        self.assertEqual(value["missing_metrics"], ["profile_clicks", "attributed_follows"])
        self.assertEqual(value["adapter_missing_metrics"], value["missing_metrics"])
        self.assertEqual(result["content_mix"], BASELINE_MIX)
        self.assertEqual(result["status"], "collecting")
        self.assertIsNone(result["last_adjusted_at"])
        raw = json.loads(self.store.rows("SELECT metrics_json FROM analytics_snapshots LIMIT 1")[0]["metrics_json"])
        self.assertIsNone(raw["profile_clicks"])
        self.assertIsNone(raw["attributed_follows"])

    def test_empty_maturity_and_wrong_window_have_distinct_reasons(self):
        self.assertEqual(refresh_decision(self.store, ACCOUNT, NOW)["input_diagnostics"]["status"],
                         "no_provider_snapshots")
        row = report(count=1)["rankings"][0]
        row.update(published_at=stamp(NOW - timedelta(hours=24)),
                   source_updated_at=stamp(NOW - timedelta(hours=1)), observed_at=stamp(NOW))
        self.seed([row])
        self.assertEqual(refresh_decision(self.store, ACCOUNT, NOW)["input_diagnostics"]["status"],
                         "no_mature_posts")
        later = NOW + timedelta(hours=72)
        value = refresh_decision(self.store, ACCOUNT, later)["input_diagnostics"]
        self.assertEqual(value["status"], "no_matching_window_snapshots")
        self.assertEqual(value["eligible_published_posts"], 1)
        self.assertEqual(value["measured_posts"], 0)

    def test_complete_zero_metrics_still_require_category_sample_gates(self):
        rows = report(count=1)["rankings"]
        for row in rows:
            row["metrics"].update(replies=0, profile_clicks=0, attributed_follows=0)
        self.seed(rows)
        value = refresh_decision(self.store, ACCOUNT, NOW)["input_diagnostics"]
        self.assertEqual(value["status"], "insufficient_category_samples")
        self.assertEqual(value["comparable_posts"], 5)
        self.assertEqual(value["missing_metrics"], [])
        self.assertEqual(value["known_metric_posts"], dict.fromkeys(
            ("replies", "profile_clicks", "attributed_follows"), 5))

    def test_diagnostics_preserve_allocation_identity_state_and_cached_asof(self):
        self.seed(report(boost={"ai_news": 5})["rankings"])
        expected = evaluate(analyse(self.store, ACCOUNT, NOW, provider="csv", age_hours=72), NOW)
        result = refresh_decision(self.store, ACCOUNT, NOW, apply=True)
        for key in ("id", "content_mix", "state", "last_adjusted_at", "status", "evidence_hash"):
            self.assertEqual(result[key], expected[key])
        self.assertEqual(result["input_diagnostics"]["status"], "evidence_available")
        cached = refresh_decision(self.store, ACCOUNT, NOW + timedelta(hours=1), apply=True)
        self.assertTrue(cached["cached"])
        self.assertEqual(cached["input_diagnostics"], result["input_diagnostics"])
        self.assertEqual(cached["id"], result["id"])
        self.assertEqual(len(self.store.rows("SELECT id FROM analytics_reports")), 1)

    def test_partial_missing_below_exposure_gate_does_not_claim_adjustment_blocked(self):
        self.seed(report(boost={"ai_news": 5})["rankings"])
        extra = report(count=1, first=1000, impressions=1)["rankings"][:1]
        extra[0]["metrics"].update(profile_clicks=None, attributed_follows=None)
        self.seed(extra)
        result = refresh_decision(self.store, ACCOUNT, NOW)
        self.assertEqual(result["status"], "adjusted")
        self.assertEqual(result["content_mix"]["ai_news"], 35)
        self.assertEqual(result["input_diagnostics"]["status"], "incomplete_conversion_metrics")
        self.assertEqual(result["input_diagnostics"]["measured_posts"], 101)
        self.assertEqual(result["input_diagnostics"]["comparable_posts"], 100)

    def test_scope_change_diagnoses_requested_provider_without_resetting_mix(self):
        self.seed(report(boost={"ai_news": 5})["rankings"])
        original = refresh_decision(self.store, ACCOUNT, NOW, apply=True)
        changed = refresh_decision(self.store, ACCOUNT, NOW + timedelta(hours=1),
                                   provider="buffer", apply=True)
        self.assertEqual(changed["status"], "scope_mismatch")
        self.assertEqual(changed["scope"]["provider"], "csv")
        self.assertEqual(changed["requested_scope"]["provider"], "buffer")
        self.assertEqual(changed["input_diagnostics"]["selected_provider"], "buffer")
        self.assertEqual(changed["input_diagnostics"]["status"], "other_provider_only")
        self.assertEqual(changed["content_mix"], original["content_mix"])
        self.assertEqual(changed["last_adjusted_at"], original["last_adjusted_at"])
        self.assertEqual(latest_decision(self.store, ACCOUNT, NOW + timedelta(hours=1))["decision"]["id"],
                         changed["id"])

    def test_counts_exclude_other_accounts_future_observations_and_outside_period(self):
        rows = report(count=1)["rankings"]
        self.seed(rows[:1], provider="buffer")
        self.seed(rows[1:2], provider="buffer", account="2234567890123456789")
        future = rows[2]
        future.update(published_at=stamp(NOW - timedelta(hours=80)),
                      source_updated_at=stamp(NOW - timedelta(hours=8)),
                      observed_at=stamp(NOW + timedelta(minutes=1)))
        self.seed([future], provider="buffer")
        old = rows[3]
        old.update(published_at=stamp(NOW - timedelta(days=35)),
                   source_updated_at=stamp(NOW - timedelta(days=32)),
                   observed_at=stamp(NOW - timedelta(days=32)))
        self.seed([old], provider="buffer")
        value = refresh_decision(self.store, ACCOUNT, NOW)["input_diagnostics"]
        self.assertEqual(value["snapshot_counts"]["buffer"], 1)
        self.assertEqual(value["post_counts"]["buffer"], 1)

    def test_old_saved_report_without_diagnostics_remains_compatible(self):
        original = refresh_decision(self.store, ACCOUNT, NOW, apply=True)
        saved = self.store.rows("SELECT id,report_json FROM analytics_reports")[0]
        raw = json.loads(saved["report_json"])
        raw["adaptive_strategy"].pop("input_diagnostics")
        self.store.execute("UPDATE analytics_reports SET report_json=? WHERE id=?", (packed(raw), saved["id"]))
        cached = refresh_decision(self.store, ACCOUNT, NOW + timedelta(hours=1), apply=True)
        self.assertTrue(cached["cached"])
        self.assertEqual(cached["id"], original["id"])
        self.assertNotIn("input_diagnostics", cached)

    def test_invalid_saved_diagnostics_are_redacted_without_resetting_core_mix(self):
        self.seed(report(boost={"ai_news": 5})["rankings"])
        original = refresh_decision(self.store, ACCOUNT, NOW, apply=True)
        saved = self.store.rows("SELECT id,report_json FROM analytics_reports")[0]
        raw = json.loads(saved["report_json"])
        raw["adaptive_strategy"]["input_diagnostics"] = {"untrusted": "source body or secret"}
        self.store.execute("UPDATE analytics_reports SET report_json=? WHERE id=?", (packed(raw), saved["id"]))
        before = self.publisher.conn.total_changes
        cached = refresh_decision(self.store, ACCOUNT, NOW + timedelta(hours=1), apply=True)
        self.assertTrue(cached["cached"])
        for key in ("id", "content_mix", "last_adjusted_at", "state", "status"):
            self.assertEqual(cached[key], original[key])
        self.assertEqual(cached["input_diagnostics"], {"status": "invalid"})
        self.assertNotIn("source body or secret", packed(cached))
        self.assertEqual(before, self.publisher.conn.total_changes)
        self.assertEqual(len(self.store.rows("SELECT id FROM analytics_reports")), 1)

    def test_diagnostic_validator_rejects_unbounded_or_inconsistent_metadata(self):
        decision = refresh_decision(self.store, ACCOUNT, NOW)
        mutations = [
            lambda v: v.update(selected_provider=["csv"]),
            lambda v: v.update(status={"untrusted": "text"}),
            lambda v: v.update(unexpected="source body"),
            lambda v: v["snapshot_counts"].update(csv=-1),
            lambda v: v["snapshot_counts"].update(csv=True),
            lambda v: v["snapshot_counts"].update(csv=2**53),
            lambda v: v["snapshot_counts"].update(untrusted=1),
            lambda v: v.update(observed_at=stamp(NOW + timedelta(hours=1))),
            lambda v: v.update(comparable_posts=1),
            lambda v: v.update(missing_metrics=["profile_clicks"]),
            lambda v: v.update(adapter_missing_metrics=["attributed_follows"]),
            lambda v: v.update(status="evidence_available"),
        ]
        for mutate in mutations:
            value = copy.deepcopy(decision["input_diagnostics"])
            mutate(value)
            with self.subTest(value=value), self.assertRaisesRegex(AnalyticsError,
                                                                  "adaptive_input_diagnostics_invalid"):
                validate_input_diagnostics(value, decision)
