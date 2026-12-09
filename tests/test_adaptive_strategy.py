"""Behavioral gates and allocation invariants for measured content feedback."""

import copy
from datetime import timedelta
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from xautoposter.adaptive_strategy import (
    CONTENT_TYPES, CONVERSION_METRICS, DEFAULT_OPTIONS, baseline, evaluate, validate_decision, validate_options,
)
from xautoposter.analytics import AnalyticsError, dated, digest, packed, stamp
from xautoposter.content_categories import BASELINE_MIX, CATEGORY_VERSION, LEGACY_CONTENT_TYPES


NOW = dated("2026-10-18T00:00:00Z")
ACCOUNT = "1234567890123456789"


def report(now=NOW, count=20, *, first=0, boost=None, impressions=500):
    rows = []
    for category_index, category in enumerate(CONTENT_TYPES):
        multiplier = (boost or {}).get(category, 1)
        for index in range(count):
            published = now - timedelta(days=4 + index % 10, hours=index // 10)
            source = published + timedelta(hours=72)
            rows.append({
                "post_id": f"{category}-{first + index}",
                "x_id": str(2111000000000000000 + category_index * 100000 + first + index),
                "content_type": category, "provider": "csv", "published_at": stamp(published),
                "source_updated_at": stamp(source), "observed_at": stamp(source + timedelta(minutes=1)),
                "metrics": {"impressions": impressions, "likes": 3,
                            "replies": multiplier, "profile_clicks": 2 * multiplier,
                            "attributed_follows": multiplier},
            })
    return {"version": 1, "account_id": ACCOUNT, "provider": "csv", "checkpoint_hours": 72,
            "period_days": 28, "snapshot_tolerance_hours": 24, "observed_at": stamp(now), "rankings": rows}


def refresh(source, now, *, new=0, first=1000, boost=None):
    result = copy.deepcopy(source)
    result["observed_at"] = stamp(now)
    if new:
        result["rankings"].extend(report(now, new, first=first, boost=boost)["rankings"])
    return result


def category(decision, name):
    return next(row for row in decision["categories"] if row["label"] == name)


def legacy_decision():
    """A synthetic adjusted decision produced by the original v1 main algorithm."""
    fixture = Path(__file__).parent / "fixtures" / "adaptive_v1_adjusted.json"
    return json.loads(fixture.read_text())["decision"]


def legacy_report():
    result = report(boost={"ai_news": 5})
    for row in result["rankings"]:
        if row["content_type"] == "project_intro":
            row["content_type"] = "quote"
            row["post_id"] = row["post_id"].replace("project_intro-", "quote-")
    return result


def legacy_baseline(options=None):
    """Synthetic v1 unbound state, using its original uniform baseline and hash."""
    result = legacy_decision()
    result.update(options=validate_options(options), content_mix=dict.fromkeys(LEGACY_CONTENT_TYPES, 20),
                  scope=None, evidence_hash=None, last_adjusted_at=None, status="collecting", previous_id=None,
                  state={"scope": None, "last_adjusted_at": None,
                         "last_adjusted_evidence_hash": None, "post_ids_at_last_adjustment": []})
    result["id"] = digest(packed({key: result[key] for key in
                                 ("version", "scope", "options", "content_mix", "evidence_hash", "state")}))
    return result


class AdaptiveStrategyTests(unittest.TestCase):
    def assert_mix(self, decision, previous=None):
        mix = decision["content_mix"]
        self.assertEqual(set(mix), set(CONTENT_TYPES))
        self.assertEqual(sum(mix.values()), 100)
        for label, value in mix.items():
            self.assertIs(type(value), int)
            self.assertGreaterEqual(value, 10)
            self.assertLessEqual(value, 40)
            if previous:
                self.assertLessEqual(abs(value - previous["content_mix"][label]), 5)
        json.dumps(decision, allow_nan=False)

    def test_neutral_baseline_is_unbound_and_options_are_copied(self):
        start = baseline(NOW)
        self.assertEqual(start["content_mix"], BASELINE_MIX)
        self.assertIsNone(start["scope"])
        self.assertIsNone(start["last_adjusted_at"])
        self.assertIsNone(start["evidence_hash"])
        self.assertEqual(start["exploration_floor_percent"], 50)
        start["options"]["metric_weights"]["replies"] = 1
        self.assertEqual(DEFAULT_OPTIONS["metric_weights"]["replies"], 30)
        self.assert_mix(baseline(NOW))

    def test_new_baseline_self_validates_or_rejects_incompatible_tighter_bounds(self):
        for options in (None, {"min_share": 15, "max_share": 30}):
            result = baseline(NOW, options=options)
            self.assertEqual(result["version"], CATEGORY_VERSION)
            self.assertEqual(validate_decision(result, NOW), result)
        for options in ({"min_share": 20}, {"min_share": 16}, {"max_share": 25}, {"max_share": 20}):
            with self.subTest(options=options):
                self.assertEqual({key: validate_options(options)[key] for key in options}, options)
                with self.assertRaisesRegex(AnalyticsError, "baseline_outside_option_bounds"):
                    baseline(NOW, options=options)
                old = legacy_baseline(options)
                self.assertEqual(validate_decision(old, NOW), old)
                with self.assertRaisesRegex(AnalyticsError, "baseline_outside_option_bounds"):
                    evaluate(legacy_report(), NOW, previous=old, options=options)

    def test_legacy_adjusted_state_transitions_once_without_performance_adjustment(self):
        old = legacy_decision()
        original = copy.deepcopy(old)
        self.assertEqual(validate_decision(old, NOW), old)
        for source in (legacy_report(), report(boost={"ai_news": 5})):
            with self.subTest(contains_project=source["rankings"][-1]["content_type"] == "project_intro"):
                later = NOW + timedelta(days=1)
                with patch("xautoposter.adaptive_strategy._allocate", side_effect=AssertionError("migration allocation")):
                    migrated = evaluate(refresh(source, later), later, previous=old)
                self.assertEqual(migrated["status"], "taxonomy_changed")
                self.assertEqual(migrated["version"], CATEGORY_VERSION)
                self.assertEqual(migrated["content_mix"], BASELINE_MIX)
                self.assertEqual(migrated["state"], old["state"])
                self.assertEqual(migrated["last_adjusted_at"], old["last_adjusted_at"])
                self.assertEqual(migrated["scope"], old["scope"])
                self.assertEqual(migrated["taxonomy_transition"]["from_id"], old["id"])
                self.assertEqual(migrated["taxonomy_transition"]["from_mix"], old["content_mix"])
                self.assertEqual(validate_decision(migrated, later), migrated)
        self.assertEqual(old, original)

    def test_taxonomy_transition_preserves_cooldown_and_used_samples_across_seven_days(self):
        source = report(boost={"ai_news": 5})
        old = legacy_decision()
        migrated = evaluate(refresh(source, NOW + timedelta(days=1)), NOW + timedelta(days=1), previous=old)
        day3 = NOW + timedelta(days=3)
        with_new = refresh(source, day3, new=5, boost={"ai_news": 5})
        waiting = evaluate(with_new, day3, previous=migrated)
        self.assertEqual(waiting["status"], "cooldown")
        self.assertEqual(waiting["state"], old["state"])
        self.assertEqual(waiting["content_mix"], BASELINE_MIX)
        self.assertEqual(waiting["taxonomy_transition"], migrated["taxonomy_transition"])
        day7 = NOW + timedelta(days=7)
        changed = evaluate(refresh(with_new, day7), day7, previous=waiting)
        self.assertEqual(changed["status"], "adjusted")
        self.assert_mix(changed, migrated)
        self.assertEqual(changed["last_adjusted_at"], stamp(day7))
        used = changed["state"]["post_ids_at_last_adjustment"]
        self.assertEqual(len(used), 125)
        repeated = evaluate(refresh(with_new, day7 + timedelta(days=7)), day7 + timedelta(days=7), previous=changed)
        self.assertEqual(repeated["status"], "unchanged_evidence")
        self.assertEqual(repeated["state"], changed["state"])
        self.assertEqual(repeated["taxonomy_transition"], migrated["taxonomy_transition"])

    def test_taxonomy_transition_does_not_clear_scope_or_options_mismatch(self):
        old = legacy_decision()
        for change, options in (({"account_id": "987654321"}, None), ({"provider": "buffer"}, None),
                                ({"checkpoint_hours": 168}, None), ({}, {"max_change": 3})):
            source = legacy_report()
            source.update(change)
            if "provider" in change:
                for row in source["rankings"]:
                    row["provider"] = change["provider"]
            result = evaluate(source, NOW, previous=old, options=options)
            self.assertEqual(result["status"], "scope_mismatch")
            self.assertEqual(result["version"], 1)
            self.assertEqual(result["state"], old["state"])
            self.assertEqual(result["content_mix"], old["content_mix"])
            self.assertNotIn("taxonomy_transition", result)

    def test_transition_provenance_is_bound_to_decision_identity(self):
        decision = evaluate(legacy_report(), NOW, previous=legacy_decision())
        for field, value in (("from_id", "a" * 64), ("reason", "different_reason"),
                             ("transitioned_at", stamp(NOW - timedelta(hours=1))),
                             ("from_mix", dict.fromkeys(LEGACY_CONTENT_TYPES, 20))):
            with self.subTest(field=field):
                corrupted = copy.deepcopy(decision)
                corrupted["taxonomy_transition"][field] = value
                with self.assertRaises(AnalyticsError):
                    validate_decision(corrupted, NOW)

    def test_every_category_needs_twenty_samples(self):
        measured = report(count=19, boost={"ai_news": 8})
        decision = evaluate(measured, NOW)
        self.assertEqual(decision["status"], "collecting")
        self.assertEqual(decision["content_mix"], BASELINE_MIX)
        self.assertTrue(all(row["comparable_count"] == 19 for row in decision["categories"]))
        self.assertTrue(all("insufficient_samples" in row["reasons"] for row in decision["categories"]))

    def test_one_under_sampled_category_keeps_every_share_fixed(self):
        measured = report(boost={"ai_news": 8})
        measured["rankings"] = [row for row in measured["rankings"]
                                 if row["content_type"] != "project_intro" or row["post_id"].endswith("-0")]
        decision = evaluate(measured, NOW)
        self.assertEqual(decision["status"], "collecting")
        self.assertEqual(decision["content_mix"]["ai_news"], 30)
        self.assertEqual(category(decision, "project_intro")["comparable_count"], 1)

    def test_minimum_publication_days_and_exposure_are_independent_gates(self):
        measured = report(impressions=200)
        for row in measured["rankings"]:
            row["published_at"] = stamp(NOW - timedelta(days=4))
            row["source_updated_at"] = stamp(NOW - timedelta(days=1))
            row["observed_at"] = stamp(NOW)
        decision = evaluate(measured, NOW)
        for row in decision["categories"]:
            self.assertEqual(row["comparable_count"], 20)
            self.assertEqual(row["publication_days"], 1)
            self.assertEqual(row["total_impressions"], 4000)
            self.assertIn("insufficient_publication_days", row["reasons"])
            self.assertIn("insufficient_impressions", row["reasons"])
        self.assertEqual(decision["status"], "collecting")

    def test_missing_metrics_are_unknown_and_never_reweighted(self):
        measured = report(boost={"ai_news": 8})
        for row in measured["rankings"]:
            row["metrics"].pop("attributed_follows")
        measured["account_daily"] = [{"metrics": {"net_follows": 9999, "profile_visits": 8888}}]
        decision = evaluate(measured, NOW)
        self.assertEqual(decision["status"], "collecting")
        self.assertEqual(decision["content_mix"], BASELINE_MIX)
        for row in decision["categories"]:
            self.assertIsNone(row["per_1000"]["attributed_follows"])
            self.assertEqual(row["metric_coverage"]["attributed_follows"]["fraction"], 0)
            self.assertEqual(row["comparable_count"], 0)
            self.assertIn("missing_metric:attributed_follows", row["reasons"])
            self.assertIsNone(row["score"])

    def test_even_one_missing_qualifying_outcome_freezes_comparison(self):
        measured = report(count=25, boost={"ai_news": 8})
        measured["rankings"][0]["metrics"]["profile_clicks"] = None
        decision = evaluate(measured, NOW)
        row = category(decision, "ai_news")
        self.assertEqual(row["comparable_count"], 24)
        self.assertEqual(row["metric_coverage"]["profile_clicks"]["fraction"], 0.96)
        self.assertIn("missing_metric:profile_clicks", row["reasons"])
        self.assertEqual(decision["status"], "collecting")

    def test_measured_zero_is_complete_and_not_missing(self):
        measured = report()
        for row in measured["rankings"]:
            for key in CONVERSION_METRICS:
                row["metrics"][key] = 0
        decision = evaluate(measured, NOW)
        self.assertEqual(decision["status"], "ready")
        for row in decision["categories"]:
            self.assertEqual(row["comparable_count"], 20)
            self.assertEqual(row["per_1000"], dict.fromkeys(CONVERSION_METRICS, 0))
            self.assertEqual(row["score"], 1)
            self.assertEqual(row["reasons"], [])

    def test_small_zero_and_unknown_exposures_do_not_enter_optimizer(self):
        for exposure in (99, 0, None):
            with self.subTest(exposure=exposure):
                measured = report()
                for row in measured["rankings"]:
                    row["metrics"]["impressions"] = exposure
                decision = evaluate(measured, NOW)
                self.assertEqual(decision["status"], "collecting")
                self.assertTrue(all(row["comparable_count"] == 0 for row in decision["categories"]))
                if exposure in (0, None):
                    self.assertTrue(all(row["per_1000"]["replies"] is None for row in decision["categories"]))
                self.assert_mix(decision)

    def test_consistent_conversion_winner_receives_bounded_share(self):
        measured = report(boost={"ai_news": 5})
        original = copy.deepcopy(measured)
        decision = evaluate(measured, NOW)
        self.assertEqual(decision["status"], "adjusted")
        self.assertEqual(decision["content_mix"]["ai_news"], 35)
        self.assertEqual(decision["last_adjusted_at"], stamp(NOW))
        self.assertEqual(measured, original)
        self.assert_mix(decision, baseline(NOW))
        winner = category(decision, "ai_news")
        for metric in CONVERSION_METRICS:
            self.assertLess(winner["shrunk_per_1000"][metric], winner["robust_per_1000"][metric])
            self.assertGreater(winner["shrunk_per_1000"][metric], decision["prior_per_1000"][metric])

    def test_one_viral_post_cannot_drive_the_mix(self):
        measured = report()
        viral = measured["rankings"][0]
        viral["metrics"].update(impressions=10000000, replies=1000000,
                                profile_clicks=1000000, attributed_follows=1000000)
        decision = evaluate(measured, NOW)
        self.assertEqual(decision["status"], "ready")
        self.assertEqual(decision["content_mix"], BASELINE_MIX)
        row = category(decision, "ai_news")
        self.assertGreater(row["per_1000"]["replies"], 90)
        self.assertEqual(row["robust_per_1000"]["replies"], 2)
        self.assertEqual(row["effective_impressions"], 19 * 500 + 1000)

    def test_raw_exposure_and_likes_do_not_become_conversion_success(self):
        measured = report()
        base = evaluate(measured, NOW)
        for row in measured["rankings"]:
            if row["content_type"] == "ai_news":
                for key in ("impressions", *CONVERSION_METRICS):
                    row["metrics"][key] *= 1000
            row["metrics"]["likes"] = 1000000000000
        decision = evaluate(measured, NOW)
        self.assertEqual(decision["status"], "ready")
        self.assertEqual(decision["content_mix"], base["content_mix"])
        self.assertTrue(all(row["score"] == 1 for row in decision["categories"]))

    def test_reordered_rows_and_render_time_keep_same_decision_identity(self):
        measured = report(boost={"ai_news": 5})
        first = evaluate(measured, NOW)
        measured["rankings"].reverse()
        second = evaluate(measured, NOW)
        self.assertEqual(first, second)
        frozen = evaluate(measured, NOW + timedelta(minutes=30), previous=first)
        self.assertEqual(frozen["status"], "unchanged_evidence")
        self.assertEqual(frozen["id"], first["id"])
        self.assertEqual(frozen["last_adjusted_at"], first["last_adjusted_at"])

    def test_duplicate_post_ids_do_not_supply_extra_samples(self):
        measured = report(count=19)
        measured["rankings"] *= 2
        decision = evaluate(measured, NOW)
        self.assertEqual(decision["excluded_counts"]["duplicate_post"], 95)
        self.assertTrue(all(row["comparable_count"] == 19 for row in decision["categories"]))
        self.assertEqual(decision["status"], "collecting")

    def test_conflicting_duplicate_and_duplicate_platform_id_are_rejected(self):
        for same_x in (False, True):
            with self.subTest(same_x=same_x):
                measured = report()
                duplicate = copy.deepcopy(measured["rankings"][0])
                if same_x:
                    duplicate["post_id"] = "another-local-id"
                else:
                    duplicate["metrics"]["replies"] += 1
                measured["rankings"].append(duplicate)
                with self.assertRaises(AnalyticsError):
                    evaluate(measured, NOW)

    def test_same_adjustment_evidence_cannot_be_reapplied_next_week(self):
        measured = report(boost={"ai_news": 5})
        first = evaluate(measured, NOW)
        later = NOW + timedelta(days=8)
        repeated = evaluate(refresh(measured, later), later, previous=first)
        self.assertEqual(repeated["status"], "unchanged_evidence")
        self.assertEqual(repeated["content_mix"], first["content_mix"])
        self.assertEqual(repeated["state"], first["state"])

    def test_new_evidence_seen_during_cooldown_remains_eligible_after_seven_days(self):
        measured = report(boost={"ai_news": 5})
        first = evaluate(measured, NOW)
        pending_time = NOW + timedelta(days=1)
        pending_report = refresh(measured, pending_time, new=5, boost={"ai_news": 5})
        pending = evaluate(pending_report, pending_time, previous=first)
        self.assertEqual(pending["status"], "cooldown")
        self.assertEqual(pending["state"], first["state"])
        due = NOW + timedelta(days=7)
        next_decision = evaluate(refresh(pending_report, due), due, previous=pending)
        self.assertEqual(next_decision["status"], "adjusted")
        self.assertEqual(next_decision["content_mix"]["ai_news"], 40)
        self.assert_mix(next_decision, pending)

    def test_new_snapshots_of_old_posts_do_not_satisfy_fresh_sample_gate(self):
        measured = report(boost={"ai_news": 5})
        first = evaluate(measured, NOW)
        later = NOW + timedelta(days=7)
        newer = refresh(measured, later)
        for row in newer["rankings"]:
            row["source_updated_at"] = stamp(dated(row["source_updated_at"]) + timedelta(hours=1))
            row["observed_at"] = stamp(later)
        decision = evaluate(newer, later, previous=first)
        self.assertNotEqual(decision["evidence_hash"], first["evidence_hash"])
        self.assertEqual(decision["status"], "insufficient_new_samples")
        self.assertTrue(all(row["new_sample_count"] == 0 for row in decision["categories"]))
        self.assertEqual(decision["last_adjusted_at"], first["last_adjusted_at"])

    def test_every_category_needs_five_new_measured_posts(self):
        measured = report(boost={"ai_news": 5})
        first = evaluate(measured, NOW)
        later = NOW + timedelta(days=7)
        four = refresh(measured, later, new=4, boost={"ai_news": 5})
        waiting = evaluate(four, later, previous=first)
        self.assertEqual(waiting["status"], "insufficient_new_samples")
        self.assertTrue(all(row["new_sample_count"] == 4 for row in waiting["categories"]))
        five = refresh(four, later, new=1, first=1004, boost={"ai_news": 5})
        next_decision = evaluate(five, later, previous=waiting)
        self.assertEqual(next_decision["status"], "adjusted")
        self.assertEqual(next_decision["content_mix"]["ai_news"], 40)

    def test_share_floor_cap_and_step_survive_multiple_weekly_adjustments(self):
        for boosts in ({"ai_news": 100}, {"ai_news": 100, "hot_take": 100, "tool_review": 100}):
            with self.subTest(boosts=boosts):
                previous = None
                for week in range(8):
                    when = NOW + timedelta(days=7 * week)
                    measured = report(when, first=week * 1000, boost=boosts)
                    decision = evaluate(measured, when, previous=previous)
                    self.assert_mix(decision, previous or baseline(when))
                    previous = decision
                if len(boosts) == 1:
                    self.assertEqual(previous["content_mix"]["ai_news"], 40)
                else:
                    self.assertEqual(previous["content_mix"]["life_discussion"], 10)
                    self.assertEqual(previous["content_mix"]["project_intro"], 10)

    def test_scope_and_option_changes_freeze_prior_and_do_not_reset_cooldown(self):
        measured = report(boost={"ai_news": 5})
        first = evaluate(measured, NOW)
        for change in ("account", "provider", "checkpoint", "period", "options"):
            with self.subTest(change=change):
                updated = refresh(measured, NOW + timedelta(hours=1))
                options = None
                if change == "account":
                    updated["account_id"] = "9999"
                elif change == "provider":
                    updated["provider"] = "buffer"
                    for row in updated["rankings"]:
                        row["provider"] = "buffer"
                elif change == "checkpoint":
                    updated["checkpoint_hours"] = 24
                elif change == "period":
                    updated["period_days"] = 42
                    options = {"period_days": 42}
                else:
                    options = {"max_change": 4}
                frozen = evaluate(updated, NOW + timedelta(hours=1), previous=first, options=options)
                self.assertEqual(frozen["status"], "scope_mismatch")
                self.assertEqual(frozen["id"], first["id"])
                self.assertEqual(frozen["content_mix"], first["content_mix"])
                self.assertEqual(frozen["state"], first["state"])
                restored = evaluate(refresh(measured, NOW + timedelta(hours=2)), NOW + timedelta(hours=2), previous=frozen)
                self.assertEqual(restored["last_adjusted_at"], first["last_adjusted_at"])
                self.assertEqual(restored["scope"], first["scope"])

    def test_wrong_initial_observation_window_is_not_an_adjustment(self):
        measured = report(boost={"ai_news": 5})
        measured["checkpoint_hours"] = 24
        decision = evaluate(measured, NOW)
        self.assertEqual(decision["status"], "scope_mismatch")
        self.assertEqual(decision["content_mix"], BASELINE_MIX)
        self.assertIsNone(decision["last_adjusted_at"])

    def test_stale_report_and_out_of_window_rows_cannot_adjust(self):
        measured = report(boost={"ai_news": 5})
        decision = evaluate(measured, NOW + timedelta(hours=25))
        self.assertEqual(decision["status"], "stale_report")
        outside = refresh(measured, NOW + timedelta(days=40))
        decision = evaluate(outside, NOW + timedelta(days=40))
        self.assertEqual(decision["status"], "collecting")
        self.assertEqual(decision["excluded_counts"]["outside_report_window"], 100)

    def test_immature_and_legacy_semantics_are_not_promoted_to_new_categories(self):
        measured = report()
        for row in measured["rankings"]:
            if row["content_type"] == "life_discussion":
                row["content_type"] = "question"
            elif row["content_type"] == "tool_review":
                row["content_type"] = "tool_share"
            elif row["content_type"] == "ai_news":
                row["source_updated_at"] = stamp(dated(row["published_at"]) + timedelta(hours=24))
        decision = evaluate(measured, NOW)
        self.assertEqual(decision["excluded_counts"]["legacy_or_unknown_category"], 40)
        self.assertEqual(decision["excluded_counts"]["checkpoint_age_mismatch"], 20)
        for name in ("life_discussion", "tool_review", "ai_news"):
            self.assertEqual(category(decision, name)["comparable_count"], 0)
        self.assertEqual(decision["status"], "collecting")

    def test_legacy_native_quote_format_does_not_complete_new_purpose_cohort(self):
        measured = report(boost={"ai_news": 5})
        for row in measured["rankings"]:
            if row["content_type"] == "project_intro":
                row["label_basis"] = "format_heuristic_v1_not_manual_category"
        decision = evaluate(measured, NOW)
        self.assertEqual(decision["status"], "collecting")
        self.assertEqual(decision["content_mix"], BASELINE_MIX)
        self.assertEqual(category(decision, "project_intro")["comparable_count"], 0)
        self.assertEqual(decision["excluded_counts"]["legacy_format_category"], 20)
        self.assertTrue(all(row["comparable_count"] == 20 for row in decision["categories"]
                            if row["label"] != "project_intro"))
        # Discarded format-only rows cannot change the optimizer evidence digest.
        without_legacy = copy.deepcopy(measured)
        without_legacy["rankings"] = [row for row in without_legacy["rankings"] if row["content_type"] != "project_intro"]
        self.assertEqual(decision["evidence_hash"], evaluate(without_legacy, NOW)["evidence_hash"])
        for accepted_basis in ("editorial_category_v2", "owner-reviewed-v2", "manual_classification_v2"):
            with self.subTest(accepted_basis=accepted_basis):
                explicitly_labeled = copy.deepcopy(measured)
                for row in explicitly_labeled["rankings"]:
                    if row["content_type"] == "project_intro":
                        row["label_basis"] = accepted_basis
                labeled = evaluate(explicitly_labeled, NOW, previous=decision)
                self.assertEqual(labeled["status"], "adjusted")
                self.assertEqual(category(labeled, "project_intro")["comparable_count"], 20)
                self.assertNotEqual(labeled["evidence_hash"], decision["evidence_hash"])
                self.assertNotIn("legacy_format_category", labeled["excluded_counts"])

    def test_quote_labels_cannot_supply_project_samples_even_with_manual_basis(self):
        measured = legacy_report()
        for row in measured["rankings"]:
            if row["content_type"] == "quote":
                row["label_basis"] = "owner-reviewed-v1"
        result = evaluate(measured, NOW)
        self.assertEqual(result["status"], "collecting")
        self.assertEqual(category(result, "project_intro")["comparable_count"], 0)
        self.assertEqual(result["excluded_counts"]["legacy_or_unknown_category"], 20)
        self.assertEqual(result["content_mix"], BASELINE_MIX)

    def test_account_daily_metrics_have_no_effect_on_identity_or_scores(self):
        measured = report(boost={"ai_news": 5})
        first = evaluate(measured, NOW)
        measured["account_daily"] = [{"day": "2026-10-17", "metrics": {
            "net_follows": 9999999, "profile_visits": 99999999, "followers_total": 999999999}}]
        second = evaluate(measured, NOW)
        self.assertEqual(first, second)

    def test_untrusted_report_values_are_rejected(self):
        for key, value in (("impressions", True), ("replies", -1), ("profile_clicks", 1.2),
                           ("attributed_follows", float("nan")), ("impressions", 2**53), ("replies", "1")):
            with self.subTest(key=key, value=value):
                measured = report()
                measured["rankings"][0]["metrics"][key] = value
                with self.assertRaises(AnalyticsError):
                    evaluate(measured, NOW)
        for mutate in (
            lambda r: r.update(account_id="bad-account"),
            lambda r: r.update(rankings={}),
            lambda r: r.update(observed_at=stamp(NOW + timedelta(hours=1))),
            lambda r: r["rankings"][0].update(provider="buffer"),
            lambda r: r["rankings"][0].update(source_updated_at="not-a-date"),
            lambda r: r["rankings"][0].update(observed_at=stamp(NOW + timedelta(hours=1))),
        ):
            measured = report()
            mutate(measured)
            with self.assertRaises(AnalyticsError):
                evaluate(measured, NOW)

    def test_invalid_or_rewritten_previous_state_is_not_a_fresh_start(self):
        measured = report(boost={"ai_news": 5})
        first = evaluate(measured, NOW)
        for mutate in (
            lambda p: p.update(last_adjusted_at=None),
            lambda p: p["state"].update(post_ids_at_last_adjustment=[]),
            lambda p: p["content_mix"].update(ai_news=20),
            lambda p: p["options"].update(max_change=4),
            lambda p: p.update(evaluated_at=stamp(NOW + timedelta(hours=1))),
            lambda p: p.update(id="a" * 64),
        ):
            previous = copy.deepcopy(first)
            mutate(previous)
            with self.assertRaises(AnalyticsError):
                evaluate(measured, NOW, previous=previous)

    def test_cached_decision_validation_rejects_tampered_mix_or_identity(self):
        decision = evaluate(report(boost={"ai_news": 5}), NOW)
        self.assertEqual(validate_decision(decision, NOW), decision)
        for field, value in (("id", "a" * 64), ("content_mix", {
                "ai_news": 80, "hot_take": 5, "tool_review": 5, "life_discussion": 5, "project_intro": 5})):
            with self.subTest(field=field):
                invalid = copy.deepcopy(decision)
                invalid[field] = value
                with self.assertRaises(AnalyticsError):
                    validate_decision(invalid, NOW)
        with self.assertRaises(AnalyticsError):
            validate_decision(None, NOW)
        with self.assertRaises(AnalyticsError):
            validate_decision(decision, NOW - timedelta(seconds=1))

    def test_options_cannot_remove_required_metrics_or_safety_bounds(self):
        for invalid in ({"unknown": 1}, {"min_posts_per_category": 19}, {"max_change": 6},
                        {"min_share": 0}, {"max_share": 100}, {"checkpoint_hours": 24},
                        {"trim_fraction": 0}, {"prior_exposure": 0}, {"period_days": 7},
                        {"min_impressions_per_post": True}, {"adjustment_interval_days": 1},
                        {"min_new_posts_per_category": 0},
                        {"metric_weights": {"replies": 50, "profile_clicks": 50, "attributed_follows": 0}},
                        {"metric_weights": {"replies": 100}}, {"minimum_score_lift": float("nan")}):
            with self.subTest(invalid=invalid), self.assertRaises(AnalyticsError):
                validate_options(invalid)
        options = validate_options({"max_change": 3, "min_posts_per_category": 30})
        self.assertEqual(options["max_change"], 3)
        self.assertEqual(options["min_posts_per_category"], 30)
        self.assertEqual(DEFAULT_OPTIONS["max_change"], 5)


if __name__ == "__main__":
    unittest.main()
