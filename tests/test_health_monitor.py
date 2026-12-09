"""Offline tests for 24-hour monitoring and false-positive avoidance."""

import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from test_system import Base, NOW, StubHTTP
from xautoposter.health_monitor import examine, main, run_check
from xautoposter.transport import RemoteError
from xautoposter.util import iso


def codes(report):
    return {x["code"] for x in report["checks"]}


class ReadOnlyHealthTests(Base):
    def record(self, *, now=NOW, status="complete", stats=None, ident="worker"):
        self.db.start_run(ident, "health-fixture:" + ident, now)
        self.db.finish_run(ident, status, now, stats or {})

    def test_recent_zero_post_run_is_healthy_not_a_false_outage(self):
        self.record(stats={"generated": 0, "submitted": 0,
                           "editorial_outcome": "audit_rejected"})
        with patch.object(self.db, "execute", wraps=self.db.execute) as database_call:
            report = examine(self.db, self.cfg, NOW)
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["checks"], [])
        self.assertEqual(report["metrics"]["last_editorial_outcome"], "audit_rejected")
        self.assertEqual(report["metrics"]["x_visibility"], "not_verified")
        self.assertTrue(all(call.args[0].lstrip().upper().startswith("SELECT")
                            for call in database_call.call_args_list))

    def test_missing_worker_and_gap_have_distinct_diagnostics(self):
        result = examine(self.db, self.cfg, NOW)
        self.assertEqual(codes(result), {"worker_missing"})
        start = NOW - timedelta(hours=20)
        self.record(now=start)
        result = examine(self.db, self.cfg, NOW)
        self.assertGreaterEqual(codes(result), {"worker_overdue", "inventory_empty_18h"})

    def test_hourly_worker_alerts_after_missed_cycles_without_changing_six_hour_profile(self):
        self.record(now=NOW - timedelta(hours=3))
        self.assertNotIn("worker_overdue", codes(examine(self.db, self.cfg, NOW)))
        self.cfg["schedule"]["interval_hours"] = 1
        self.assertIn("worker_overdue", codes(examine(self.db, self.cfg, NOW)))

    def test_generator_deferred_keeps_evidence_without_draft_or_credentials(self):
        self.record(status="deferred", stats={
            "generation_deferred": True, "generation_stage": "compose",
            "generation_error_code": "network_timeout",
            "editorial_outcome": "generation_deferred",
            "private_text": "private-body-MUST-NOT-LEAK",
        })
        result = examine(self.db, self.cfg, NOW)
        self.assertEqual(result["status"], "critical")
        self.assertGreaterEqual(codes(result), {"worker_failed", "generation_deferred"})
        self.assertEqual(result["metrics"]["last_generation_stage"], "compose")
        self.assertNotIn("private-body-MUST-NOT-LEAK", json.dumps(result))

    def test_x_sampler_is_independently_monitored_and_does_not_mask_worker(self):
        self.record()
        self.cfg["x_tracking"]["enabled"] = True
        first = examine(self.db, self.cfg, NOW, x_sampler_enabled=False)
        self.assertIn("x_sampler_disabled", codes(first))
        self.assertIn("x_sampler_missing", codes(first))
        self.db.start_run("agent", "x-agent-reach:fixture", NOW)
        self.db.finish_run("agent", "x_agent_reach_complete", NOW, {})
        second = examine(self.db, self.cfg, NOW)
        self.assertNotIn("x_sampler_missing", codes(second))
        self.assertNotIn("worker_overdue", codes(second))
        self.assertEqual(second["status"], "ok")

    def test_older_sampler_and_failed_sampler_are_reported_separately(self):
        self.record()
        self.cfg["x_tracking"]["enabled"] = True
        old = NOW - timedelta(hours=6)
        self.db.start_run("agent", "x-agent-reach:old", old)
        self.db.finish_run("agent", "x_agent_reach_failed", old, {})
        result = examine(self.db, self.cfg, NOW)
        self.assertGreaterEqual(codes(result), {"x_sampler_failed", "x_sampler_stale"})

    def test_uncertain_delivery_and_past_due_queue(self):
        self.record()
        post = self.seed(9)
        self.db.update_post(post["id"], NOW, status="queued",
                            due_at=iso(NOW - timedelta(hours=9)))
        result = examine(self.db, self.cfg, NOW)
        self.assertIn("queue_reconciliation_late", codes(result))
        self.db.update_post(post["id"], NOW, status="uncertain")
        self.assertIn("delivery_uncertain", codes(examine(self.db, self.cfg, NOW)))

    def test_unconfirmed_ai_usage_is_not_autocleared(self):
        self.record()
        self.db.reserve_api("openai", "compose", "fixture", 0.12,
                            NOW - timedelta(minutes=25))
        result = examine(self.db, self.cfg, NOW)
        self.assertIn("ai_reservation_unknown", codes(result))
        self.assertEqual(result["metrics"]["unconfirmed_ai_requests"], 1)
        row = self.db.one("SELECT result,effective_usd FROM api_usage")
        self.assertEqual(row["result"], "reserved")
        self.assertGreater(row["effective_usd"], 0)

    def test_source_failures_are_not_confused_with_normal_low_quality(self):
        self.record(stats={"source_diagnostics": [
            {"status": "read_ok"}, {"status": "read_failed"}],
            "editorial_outcome": "audit_rejected"}, ident="worker1")
        result = examine(self.db, self.cfg, NOW)
        self.assertEqual(codes(result), {"source_partial_unavailable"})
        self.db.finish_run("worker1", "complete", NOW, {
            "source_diagnostics": [{"status": "read_failed"}, {"status": "read_failed"}]
        })
        result = examine(self.db, self.cfg, NOW)
        self.assertEqual(codes(result), {"source_all_unavailable"})

    def test_paused_runtime_is_not_a_missing_worker_failure(self):
        self.db.set_paused(True, "fixture", NOW)
        result = examine(self.db, self.cfg, NOW, enabled=False)
        self.assertIn("operator_paused", codes(result))
        self.assertIn("runtime_disabled", codes(result))
        self.assertNotIn("worker_missing", codes(result))

    def test_bad_schema_or_database_returns_safe_critical_code(self):
        with patch.object(self.db, "one", side_effect=ValueError("PRIVATE credential")):
            report = examine(self.db, self.cfg, NOW)
        self.assertEqual(codes(report), {"database_unavailable"})
        self.assertNotIn("PRIVATE", json.dumps(report))

    def test_buffer_probe_is_one_read_and_no_mutation(self):
        self.record()
        payload = {"data": {"channel": {
            "id": "chan", "organizationId": "org", "service": "twitter",
            "timezone": self.cfg["schedule"]["timezone"], "isQueuePaused": False,
            "isDisconnected": False, "isLocked": False,
        }}}
        http = StubHTTP([payload])
        report = examine(self.db, self.cfg, NOW, probe_buffer=True,
                         buffer_key="fixture-secret", buffer_org="org",
                         buffer_channel="chan", buffer_http=http)
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["metrics"]["buffer_probe"], "verified_readonly")
        self.assertEqual(len(http.calls), 1)
        url, kwargs = http.calls[0]
        self.assertEqual(url, "https://api.buffer.com")
        self.assertFalse(kwargs["safe_read"])
        self.assertIn("query(", kwargs["payload"]["query"])
        self.assertNotIn("mutation", kwargs["payload"]["query"])
        self.assertNotIn("fixture-secret", json.dumps(report))

    def test_buffer_pause_identity_and_network_errors(self):
        self.record()
        payload = {"data": {"channel": {
            "id": "chan", "organizationId": "org", "service": "twitter",
            "timezone": self.cfg["schedule"]["timezone"], "isQueuePaused": True,
            "isDisconnected": False, "isLocked": False,
        }}}
        result = examine(self.db, self.cfg, NOW, probe_buffer=True,
                         buffer_key="key", buffer_org="org",
                         buffer_channel="chan", buffer_http=StubHTTP([payload]))
        self.assertIn("buffer_channel_paused", codes(result))
        result = examine(self.db, self.cfg, NOW, probe_buffer=True,
                         buffer_key="key", buffer_org="different",
                         buffer_channel="chan", buffer_http=StubHTTP([payload]))
        self.assertIn("buffer_identity_mismatch", codes(result))
        result = examine(self.db, self.cfg, NOW, probe_buffer=True,
                         buffer_key="key", buffer_org="org",
                         buffer_channel="chan", buffer_http=StubHTTP([RemoteError("SECRET", 401)]))
        self.assertIn("buffer_auth_rejected", codes(result))
        self.assertNotIn("SECRET", json.dumps(result))

    def test_fresh_sending_is_not_an_unconfirmed_delivery(self):
        self.record()
        post = self.seed(200)
        self.db.update_post(post["id"], NOW, status="sending", submitted_at=iso(NOW))
        self.assertNotIn("delivery_uncertain", codes(examine(self.db, self.cfg, NOW)))
        later = NOW + timedelta(minutes=20)
        self.assertIn("delivery_uncertain", codes(examine(self.db, self.cfg, later)))

    def test_running_worker_does_not_hide_previous_generation_failure(self):
        self.record(status="deferred", stats={"generation_deferred": True})
        self.db.start_run("next-running", "next-bucket", NOW + timedelta(minutes=1))
        report = examine(self.db, self.cfg, NOW + timedelta(minutes=2))
        self.assertEqual(report["metrics"]["last_worker_status"], "running")
        self.assertIn("generation_deferred", codes(report))
        self.assertIn("worker_failed", codes(report))

    def test_same_second_failure_wins_over_success_until_later_success(self):
        for state in ("deferred", "failed"):
            with self.subTest(state=state):
                self.db.execute("DELETE FROM runs")
                self.record(status="complete", ident="z-success")
                self.record(status=state, ident="a-failure")
                report = examine(self.db, self.cfg, NOW)
                self.assertEqual(report["metrics"]["last_worker_status"], state)
                self.assertIn("worker_failed", codes(report))
                later = NOW + timedelta(seconds=1)
                self.record(now=later, status="complete", ident="later-success")
                report = examine(self.db, self.cfg, later)
                self.assertEqual(report["metrics"]["last_worker_status"], "complete")
                self.assertNotIn("worker_failed", codes(report))

    def test_running_worker_prior_completed_query_preserves_same_second_failure(self):
        self.record(status="complete", ident="z-success")
        self.record(status="deferred", stats={"generation_deferred": True}, ident="a-failure")
        later = NOW + timedelta(seconds=1)
        self.db.start_run("running", "next-running", later)
        report = examine(self.db, self.cfg, later)
        self.assertEqual(report["metrics"]["last_worker_status"], "running")
        self.assertIn("generation_deferred", codes(report))
        self.assertIn("worker_failed", codes(report))

    def test_capacity_limited_or_paused_run_not_called_missing(self):
        self.record(status="capacity_or_budget_limited")
        self.assertIn("worker_capacity_limited", codes(examine(self.db, self.cfg, NOW)))
        self.db.finish_run("worker", "paused", NOW, {})
        self.assertNotIn("worker_missing", codes(examine(self.db, self.cfg, NOW)))

    def test_buffer_budget_guard_blocks_monitor_network(self):
        self.record()
        self.cfg["buffer"]["daily_request_budget"] = 1
        self.db.reserve_api("buffer", "query", "", 0, NOW)
        http = StubHTTP([])
        result = examine(self.db, self.cfg, NOW, probe_buffer=True,
                         buffer_key="key", buffer_org="org",
                         buffer_channel="chan", buffer_http=http)
        self.assertIn("buffer_probe_rate_limited", codes(result))
        self.assertEqual(http.calls, [])

    def test_buffer_read_is_charged_against_shared_request_ledger(self):
        self.record()
        payload = {"data": {"channel": {
            "id": "chan", "organizationId": "org", "service": "twitter",
            "timezone": self.cfg["schedule"]["timezone"],
            "isQueuePaused": False, "isDisconnected": False, "isLocked": False,
        }}}
        before = self.db.api_total("buffer", NOW)["calls"]
        result = examine(self.db, self.cfg, NOW, probe_buffer=True,
                         buffer_key="key", buffer_org="org",
                         buffer_channel="chan", buffer_http=StubHTTP([payload]))
        self.assertEqual(result["metrics"]["buffer_probe"], "verified_readonly")
        self.assertEqual(self.db.api_total("buffer", NOW)["calls"], before + 1)
        self.assertEqual(len(self.db.posts(["ready", "queued", "uncertain"])), 0)

    def test_invalid_model_stage_is_a_diagnostic_warning_not_database_failure(self):
        self.record(stats={"generation_stage": {"private": "cannot expose this"}})
        result = examine(self.db, self.cfg, NOW)
        self.assertIn("run_diagnostics_invalid", codes(result))
        self.assertNotIn("database_unavailable", codes(result))
        self.assertNotIn("cannot expose this", json.dumps(result))

    def test_valid_x_collector_heartbeat_is_not_always_a_usable_snapshot(self):
        self.record()
        self.cfg["x_tracking"]["enabled"] = True
        self.db.start_run("agent", "x-agent-reach:fixture", NOW)
        sample = {"x_trends": {"status": "discovery_only", "observed_at": iso(NOW)}}
        self.db.finish_run("agent", "x_agent_reach_complete", NOW, sample)
        result = examine(self.db, self.cfg, NOW)
        self.assertIn("x_snapshot_unusable", codes(result))
        self.assertNotIn("x_sampler_failed", codes(result))

    def test_invalid_configuration_or_missing_db_is_reported_without_io(self):
        with patch("xautoposter.health_monitor.load", side_effect=ValueError("private")):
            result = run_check(database_url="fixture")
        self.assertEqual(codes(result), {"configuration_invalid"})
        with patch.dict("os.environ", {"DATABASE_URL": ""}):
            result = run_check(database_url="")
        self.assertEqual(codes(result), {"database_url_missing"})

    def test_main_offline_file_and_exit_codes(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "health.json"
            with patch("xautoposter.health_monitor.run_check",
                       return_value={"version": 1, "observed_at_utc": iso(NOW),
                                     "status": "critical", "checks": [
                                         {"code": "worker_overdue", "component": "schedule",
                                          "message": "固定警告", "severity": "critical"}],
                                     "metrics": {}}):
                with patch("builtins.print"):
                    self.assertEqual(main(["--report", str(p)]), 1)
            self.assertEqual(json.loads(p.read_text())["status"], "critical")


if __name__ == "__main__":
    unittest.main()
