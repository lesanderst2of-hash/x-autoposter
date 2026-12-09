"""Checkpoint pacing with in-memory ledgers and fake provider reads only."""

import unittest
from dataclasses import replace
from datetime import timedelta, timezone
from unittest.mock import patch

from xautoposter.ai import BudgetExceeded
from xautoposter.analytics import AnalyticsError, Store, dated
from xautoposter.analytics_providers import Options, sync
from xautoposter.transport import RemoteError


NOW = dated("2026-10-22T23:55:00Z")
ACCOUNT = "1234567890123456789"


class MissingMetrics:
    name = "buffer"

    def __init__(self, error=None):
        self.posts = []
        self.error = error

    def fetch(self, post, now):
        self.posts.append(post["id"])
        if self.error:
            raise self.error
        return None


class SamplerPacingTests(unittest.TestCase):
    def setUp(self):
        self.store = Store.local(":memory:")
        self.store.install_local()
        self.addCleanup(self.store.conn.close)
        self.options = Options(enabled=True, approval_ref="synthetic pacing fixture",
                               daily_calls=10, max_posts_per_run=1)

    def post(self, name, *, hours=30):
        index = len(self.store.rows("SELECT id FROM analytics_posts")) + 1
        self.store.register(
            local_id=name, account_id=ACCOUNT, x_id=str(2111000000000000000 + index),
            identity_basis="owner_csv", text="Synthetic checkpoint " + name,
            published_at=NOW - timedelta(hours=hours), content_type="ai_news",
            topic="Synthetic fixture", now=NOW,
        )
        self.store.checkpoints(name, "buffer")

    def sample(self, provider, *, now=NOW, options=None):
        return sync(self.store, ACCOUNT, provider, options or self.options, now)

    def test_waiting_attempt_today_does_not_hide_next_due_post(self):
        self.post("first", hours=31)
        self.post("second")
        provider = MissingMetrics()
        first = self.sample(provider)
        self.assertEqual(first["missing_metrics"], 1)
        self.assertEqual([r["post_id"] for r in self.store.plan(ACCOUNT, "buffer", NOW)["due"]],
                         ["second"])
        second = self.sample(provider, now=NOW + timedelta(minutes=1))
        self.assertEqual(second["attempted"], 1)
        self.assertIsNone(second["stopped"])
        self.assertEqual(provider.posts, ["first", "second"])
        third = self.sample(provider, now=NOW + timedelta(minutes=2))
        self.assertEqual(third["attempted"], 0)
        self.assertEqual(provider.posts, ["first", "second"])
        self.assertEqual(len(self.store.rows("SELECT id FROM analytics_operations")), 2)

    def test_completed_concurrent_attempt_is_skipped_without_using_this_run_limit(self):
        self.post("first", hours=31)
        self.post("second")
        provider = MissingMetrics()
        reserve = self.store.reserve_checkpoint
        raced = []

        def concurrent_finish(row, now, **limits):
            if not raced:
                raced.append(row["post_id"])
                operation = reserve(row, now, **limits)
                self.store.finish(operation, "success", now)
            return reserve(row, now, **limits)

        with patch.object(self.store, "reserve_checkpoint", side_effect=concurrent_finish):
            result = self.sample(provider)
        self.assertEqual(raced, ["first"])
        self.assertEqual(provider.posts, ["second"])
        self.assertEqual(result["attempted"], 1)
        self.assertIsNone(result["stopped"])
        self.assertEqual(len(self.store.rows("SELECT id FROM analytics_operations")), 2)

    def test_concurrent_window_completed_by_other_evidence_is_skipped(self):
        self.post("first", hours=31)
        self.post("second")
        reserve = self.store.reserve_checkpoint
        raced = []

        def concurrent_snapshot(row, now, **limits):
            if not raced:
                raced.append(row["post_id"])
                self.store.snapshot("first", "buffer", now, now, {"impressions": 10},
                                    x_id=self.store.post("first")["x_id"])
            return reserve(row, now, **limits)

        provider = MissingMetrics()
        with patch.object(self.store, "reserve_checkpoint", side_effect=concurrent_snapshot):
            result = self.sample(provider)
        self.assertEqual(provider.posts, ["second"])
        self.assertEqual(result["attempted"], 1)
        self.assertEqual(self.store.rows(
            "SELECT status FROM analytics_checkpoints WHERE post_id='first' AND age_hours=24"
        ), [{"status": "complete"}])

    def test_concurrent_unresolved_reservation_still_stops_every_post(self):
        self.post("first", hours=31)
        self.post("second")
        reserve = self.store.reserve_checkpoint
        raced = []

        def concurrent_reserve(row, now, **limits):
            if not raced:
                raced.append(reserve(row, now, **limits))
            return reserve(row, now, **limits)

        provider = MissingMetrics()
        with patch.object(self.store, "reserve_checkpoint", side_effect=concurrent_reserve):
            result = self.sample(provider)
        self.assertEqual(result["stopped"], "provider_stopped_reconciliation_required")
        self.assertEqual(provider.posts, [])
        self.assertEqual(self.store.rows("SELECT status FROM analytics_operations"),
                         [{"status": "reserved"}])

    def test_actual_requests_keep_run_and_daily_limits(self):
        for index in range(4):
            self.post("post-" + str(index), hours=31 - index / 4)
        provider = MissingMetrics()
        options = replace(self.options, daily_calls=2, max_posts_per_run=2)
        result = self.sample(provider, options=options)
        self.assertEqual(result["attempted"], 2)
        self.assertEqual(len(provider.posts), 2)
        result = self.sample(provider, options=options)
        self.assertEqual(result["stopped"], "analytics_daily_limit")
        self.assertEqual(result["attempted"], 0)
        self.assertEqual(len(provider.posts), 2)
        self.assertEqual(len(self.store.rows("SELECT id FROM analytics_operations")), 2)

    def test_provider_failures_and_shared_budget_stop_before_next_post(self):
        for error, stopped in ((RemoteError("synthetic auth", 401), "auth_failed"),
                               (RemoteError("synthetic permission", 403), "permission_denied"),
                               (RemoteError("synthetic rate", 429), "rate_limited"),
                               (RemoteError("synthetic unknown", 500), "unknown"),
                               (BudgetExceeded(), "existing_budget_or_cooldown")):
            with self.subTest(stopped=stopped):
                self.setUp()
                self.post("first", hours=31)
                self.post("second")
                provider = MissingMetrics(error)
                result = self.sample(provider, options=replace(self.options, max_posts_per_run=2))
                self.assertEqual(result["stopped"], stopped)
                self.assertEqual(result["attempted"], 1)
                self.assertEqual(provider.posts, ["first"])
                self.assertEqual(len(self.store.rows("SELECT id FROM analytics_operations")), 1)
                if stopped != "existing_budget_or_cooldown":
                    with self.assertRaisesRegex(AnalyticsError, "provider_stopped"):
                        self.sample(provider)
                    self.assertEqual(provider.posts, ["first"])

    def test_other_reservation_errors_are_not_treated_as_row_conflicts(self):
        self.post("first", hours=31)
        self.post("second")
        provider = MissingMetrics()
        with patch.object(self.store, "reserve_checkpoint",
                          side_effect=AnalyticsError("unexpected_reservation_failure")) as reserve:
            result = self.sample(provider)
        self.assertEqual(reserve.call_count, 1)
        self.assertEqual(result["stopped"], "unexpected_reservation_failure")
        self.assertEqual(provider.posts, [])
        self.assertEqual(self.store.rows("SELECT id FROM analytics_operations"), [])

    def test_waiting_window_can_retry_on_next_utc_day_within_original_deadline(self):
        self.post("first")
        provider = MissingMetrics()
        self.sample(provider)
        # A different local date does not grant a second attempt in the same UTC day.
        same_time = NOW.astimezone(timezone(timedelta(hours=8)))
        self.assertEqual(self.sample(provider, now=same_time)["attempted"], 0)
        result = self.sample(provider, now=NOW + timedelta(minutes=10))
        self.assertEqual(result["attempted"], 1)
        self.assertEqual(provider.posts, ["first", "first"])
        self.assertEqual(len(self.store.rows("SELECT id FROM analytics_operations")), 2)

    def test_expired_window_stays_derived_missed_and_is_never_retried(self):
        self.post("first", hours=48)
        provider = MissingMetrics()
        self.sample(provider)  # The deadline itself remains inclusive.
        later = NOW + timedelta(minutes=10)
        result = self.sample(provider, now=later)
        self.assertEqual(result["attempted"], 0)
        self.assertEqual(provider.posts, ["first"])
        plan = self.store.plan(ACCOUNT, "buffer", later)
        self.assertEqual([r["age_hours"] for r in plan["missed"]], [24])
        self.assertEqual(self.store.rows(
            "SELECT status FROM analytics_checkpoints WHERE age_hours=24"
        ), [{"status": "waiting"}])


if __name__ == "__main__":
    unittest.main()
