"""Offline regressions for durable worker attempts and non-destructive retention."""

import json
from contextlib import nullcontext
from datetime import timedelta
from unittest.mock import patch

from test_system import Base, NOW
from xautoposter.ai import BudgetExceeded
from xautoposter.demo import news_fixtures
from xautoposter.health_monitor import examine
from xautoposter.scheduling import bucket_key
from xautoposter.transport import RemoteError
from xautoposter.util import iso


class PreflightAttemptTests(Base):
    def attempt(self, result):
        return self.db.one("SELECT * FROM runs WHERE id=?", (result["preflight_attempt_id"],))

    def test_snapshot_failure_is_durable_before_request_and_visible_to_health(self):
        previous = NOW
        self.db.start_run("previous", "previous", previous)
        self.db.finish_run("previous", "complete", previous, {})

        def fail_read(*args):
            current = self.db.one("SELECT * FROM runs WHERE status='running'")
            self.assertIsNotNone(current)
            self.assertTrue(current["bucket"].startswith("preflight:"))
            raise RemoteError("fixture-secret-in-provider-response", 503)

        with patch.object(self.buffer, "snapshot", side_effect=fail_read) as snapshot:
            result = self.pipeline.run(NOW, run_id="worker")
        snapshot.assert_called_once()
        row = self.attempt(result)
        self.assertEqual(row["status"], "deferred")
        self.assertEqual(json.loads(row["stats_json"]), result)
        self.assertNotIn("fixture-secret", json.dumps(row))
        self.assertIsNone(self.db.one("SELECT id FROM runs WHERE bucket=?", (bucket_key(NOW, self.cfg),)))
        report = examine(self.db, self.cfg, NOW)
        self.assertEqual(report["metrics"]["last_worker_status"], "deferred")
        self.assertIn("worker_failed", {item["code"] for item in report["checks"]})
        self.assertEqual(self.ai.calls, 0)
        self.assertEqual(self.buffer.create_calls, 0)

    def test_budget_failure_records_attempt_without_new_budget_or_business_claim(self):
        charge = self.db.reserve_api("buffer", "query", "", 0, NOW)
        before = self.db.rows("SELECT * FROM api_usage")
        with patch.object(self.buffer, "snapshot", side_effect=BudgetExceeded) as snapshot:
            result = self.pipeline.run(NOW)
        snapshot.assert_called_once()
        self.assertEqual(self.attempt(result)["status"], "deferred")
        self.assertEqual(self.db.rows("SELECT * FROM api_usage"), before)
        self.assertEqual(before[0]["id"], charge)

    def test_successful_preflight_does_not_mask_previous_failed_worker_in_health_query(self):
        self.db.start_run("failed-worker", "worker-bucket", NOW)
        self.db.finish_run("failed-worker", "failed", NOW, {})
        later = NOW + timedelta(minutes=1)
        self.db.start_run("preflight-only", "preflight:fixture", later)
        self.db.finish_run("preflight-only", "preflight_complete", later, {})
        report = examine(self.db, self.cfg, later)
        self.assertEqual(report["metrics"]["last_worker_status"], "failed")
        self.assertIn("worker_failed", {item["code"] for item in report["checks"]})

    def test_unexpected_preflight_failure_survives_an_alert_failure(self):
        with patch.object(self.buffer, "snapshot", side_effect=ValueError("private body")), \
                patch.object(self.pipeline, "halt", side_effect=RuntimeError("alert failure")):
            with self.assertRaises(RuntimeError):
                self.pipeline.run(NOW)
        row = self.db.one("SELECT * FROM runs")
        self.assertEqual(row["status"], "failed")
        self.assertEqual(json.loads(row["stats_json"])["status"], "failed")
        self.assertNotIn("private body", json.dumps(row))
        self.assertEqual(self.ai.calls, 0)

    def test_pause_then_resume_same_bucket_and_workflow_id(self):
        self.db.set_paused(True, "operator", NOW)
        first = self.pipeline.run(NOW, run_id="same-workflow")
        self.assertEqual(first["status"], "paused")
        paused_row = self.attempt(first)
        self.assertEqual(paused_row["status"], "paused")
        self.assertIsNone(self.db.one("SELECT id FROM runs WHERE id='same-workflow'"))
        self.db.set_paused(False, "operator resumed", NOW + timedelta(minutes=1))
        second = self.pipeline.run(NOW + timedelta(minutes=1), run_id="same-workflow")
        self.assertEqual(second["status"], "complete")
        self.assertEqual(second["submitted"], 5)
        self.assertEqual(self.attempt(first), paused_row)
        self.assertEqual(self.attempt(second)["status"], "preflight_complete")
        self.assertEqual(self.db.one("SELECT status FROM runs WHERE id='same-workflow'")["status"], "complete")

    def test_paused_remote_queue_does_not_consume_normal_bucket(self):
        original = self.buffer.snapshot

        def paused(*args):
            result = original(*args)
            result["channel"]["isQueuePaused"] = True
            return result

        with patch.object(self.buffer, "snapshot", side_effect=paused):
            first = self.pipeline.run(NOW, run_id="queue-recovery")
        self.assertEqual(first["status"], "paused")
        self.assertEqual(self.ai.calls, 0)
        self.assertEqual(self.pipeline.run(NOW, run_id="queue-recovery")["submitted"], 5)

    def test_duplicate_snapshot_failure_preserves_original_workflow_record(self):
        self.pipeline.run(NOW, run_id="original")
        original = self.db.one("SELECT * FROM runs WHERE id='original'")
        calls = self.ai.calls
        with patch.object(self.buffer, "snapshot", side_effect=RemoteError("private", 429)) as snapshot:
            failed = self.pipeline.run(NOW + timedelta(minutes=1), run_id="original")
        snapshot.assert_called_once()
        self.assertEqual(self.attempt(failed)["status"], "deferred")
        self.assertEqual(self.db.one("SELECT * FROM runs WHERE id='original'"), original)
        result = self.pipeline.run(NOW + timedelta(minutes=2), run_id="original")
        self.assertEqual(result["status"], "duplicate_task_skipped")
        self.assertEqual(self.attempt(result)["status"], "duplicate_task_skipped")
        self.assertEqual(self.ai.calls, calls)
        self.assertEqual(self.buffer.create_calls, 5)

    def test_unknown_result_reconciles_while_paused_without_resending(self):
        self.buffer.mode = "timeout_accepted"
        first = self.pipeline.run(NOW, run_id="unknown")
        original = self.db.one("SELECT * FROM runs WHERE id='unknown'")
        self.assertEqual(len(self.db.posts(["uncertain"])), 1)
        calls = self.ai.calls
        self.buffer.mode = "ok"
        second = self.pipeline.run(NOW + timedelta(minutes=2), run_id="unknown")
        self.assertEqual(first["status"], "paused")
        self.assertEqual(second["status"], "paused")
        self.assertEqual(len(self.db.posts(["uncertain"])), 0)
        self.assertEqual(len(self.db.posts(["queued"])), 1)
        self.assertEqual(self.db.one("SELECT * FROM runs WHERE id='unknown'"), original)
        self.assertEqual(self.buffer.create_calls, 1)
        self.assertEqual(self.ai.calls, calls)

    def test_lock_and_runtime_gate_skip_without_attempt_or_provider_access(self):
        with patch.object(self.buffer, "snapshot", side_effect=AssertionError("network forbidden")):
            self.assertEqual(self.pipeline.run(NOW, enabled=False)["status"], "runtime_gate_disabled")
            with patch.object(self.db, "lock", return_value=nullcontext(False)):
                self.assertEqual(self.pipeline.run(NOW)["status"], "concurrent_run_skipped")
        self.assertEqual(self.db.rows("SELECT * FROM runs"), [])


class LedgerRetentionTests(Base):
    def test_all_old_cost_states_and_tokens_are_preserved_and_still_enforced(self):
        old = NOW - timedelta(days=101)
        reserved = self.db.reserve_api("openai", "compose", "fixture", .125, old)
        charged = self.db.reserve_api("openai", "audit", "fixture", .02, old)
        self.db.charge_api(charged, .01, 120, 80, "charged")
        rejected = self.db.reserve_api("buffer", "query", "", 0, old)
        self.db.charge_api(rejected, 0, None, None, "rejected")
        before = self.db.rows("SELECT * FROM api_usage ORDER BY id")
        self.db.prune(NOW, self.cfg["retention"])
        self.db.prune(NOW + timedelta(days=500), self.cfg["retention"])
        self.assertEqual(self.db.rows("SELECT * FROM api_usage ORDER BY id"), before)
        self.assertEqual({r["id"] for r in before}, {reserved, charged, rejected})
        with self.assertRaises(BudgetExceeded):
            self.db.guarded_reserve("openai", "compose", "fixture", .01, NOW,
                                    [(old - timedelta(seconds=1), .14, "cost")])
        self.assertEqual(self.db.rows("SELECT * FROM api_usage ORDER BY id"), before)

    def test_unknown_failed_paused_and_unresolved_runs_and_all_events_survive(self):
        old = NOW - timedelta(days=101)
        statuses = ["running", "failed", "deferred", "paused", "uncertain", "future_unknown",
                    "x_agent_reach_failed", "capacity_or_budget_limited"]
        for state in statuses:
            self.db.start_run(state, state, old)
            if state != "running":
                self.db.finish_run(state, state, old, {"evidence": state})
            self.db.event("failure_" + state, "bounded audit evidence", old, "info")
        self.db.start_run("success-with-error", "success-with-error", old)
        self.db.finish_run("success-with-error", "complete", old, {}, "unresolved")
        for index, state in enumerate(("ready", "sending", "uncertain", "queued", "failed")):
            run_id = "success-unresolved-post-" + state
            self.db.start_run(run_id, run_id, old)
            self.db.finish_run(run_id, "complete", old, {})
            post = self.seed(77 + index, old)
            self.db.execute("UPDATE posts SET run_id=?,status=? WHERE id=?", (run_id, state, post["id"]))
        before_runs = self.db.rows("SELECT * FROM runs ORDER BY id")
        before_events = self.db.rows("SELECT * FROM events ORDER BY id")
        self.db.prune(NOW, self.cfg["retention"])
        self.assertEqual(self.db.rows("SELECT * FROM runs ORDER BY id"), before_runs)
        self.assertEqual(self.db.rows("SELECT * FROM events ORDER BY id"), before_events)

    def test_safe_compaction_removes_old_bodies_not_identities_or_failed_job_counters(self):
        old = NOW - timedelta(days=101)
        news = news_fixtures(old, count=1)
        self.db.add_news(news, old)
        self.db.start_run("settled", "settled", old)
        self.db.finish_run("settled", "complete", old, {})
        for ident, state, failures in (("done", "complete", 0), ("failed", "discarded", 2),
                                       ("pending", "drafted", 1)):
            self.db.save_content_job(ident, "policy", state, {"news": news}, old, old)
            self.db.execute("UPDATE content_jobs SET failures=? WHERE id=?", (failures, ident))
        pending = self.db.one("SELECT * FROM content_jobs WHERE id='pending'")
        self.db.prune(NOW, self.cfg["retention"])
        body = self.db.one("SELECT * FROM news")
        self.assertEqual(body["summary"], "")
        self.assertEqual(body["id"], news[0]["id"])
        self.assertEqual(body["url"], news[0]["url"])
        self.assertIsNone(self.db.one("SELECT id FROM runs WHERE id='settled'"))
        self.assertIsNone(self.db.one("SELECT id FROM content_jobs WHERE id='done'"))
        failed = self.db.one("SELECT * FROM content_jobs WHERE id='failed'")
        self.assertEqual(failed["failures"], 2)
        self.assertEqual(failed["updated_at"], iso(old))
        self.assertNotIn("news", json.loads(failed["payload_json"]))
        self.assertEqual(self.db.one("SELECT * FROM content_jobs WHERE id='pending'"), pending)
        changes = self.db.conn.total_changes
        self.db.prune(NOW, self.cfg["retention"])
        self.assertEqual(self.db.conn.total_changes, changes)
