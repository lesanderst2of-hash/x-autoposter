"""Regression coverage for interrupted generation; no production or provider calls."""

import copy
import json
import os
import unittest
from contextlib import ExitStack, nullcontext
from datetime import timedelta
from unittest.mock import Mock, patch

from test_system import Base, NOW
from xautoposter import cli
from xautoposter.ai import BudgetExceeded, ContentResponseError, OpenAI
from xautoposter.config import load
from xautoposter.pipeline import _generation_error_code
from xautoposter.transport import HTTP, RemoteError
from xautoposter.util import iso


class GenerationFailureTests(Base):
    def fail_stage(self, stage, error, run_id="failure-fixture"):
        with patch.object(self.ai, stage, side_effect=error) as call:
            result = self.pipeline.run(NOW, run_id=run_id)
        call.assert_called_once()
        self.assertEqual(result["status"], "deferred")
        self.assertTrue(result["generation_deferred"])
        self.assertEqual(result["generation_stage"], stage)
        self.assertEqual(result["generated"], 0)
        self.assertEqual(result["submitted"], 0)
        self.assertFalse(self.db.paused()["paused"])
        row = self.db.one("SELECT status,stats_json FROM runs WHERE id=?", (run_id,))
        self.assertEqual(row["status"], "deferred")
        self.assertEqual(json.loads(row["stats_json"]), result)
        return result

    def test_compose_timeout_is_deferred_and_keeps_selected_checkpoint(self):
        later = NOW + timedelta(seconds=90)
        self.pipeline.clock = lambda: later
        with patch.object(self.ai, "audit", wraps=self.ai.audit) as audit:
            result = self.fail_stage("compose", RemoteError("private remote body", kind="network_timeout"))
        audit.assert_not_called()
        self.assertEqual(result["editorial_outcome"], "generation_deferred")
        self.assertEqual(result["generation_error_code"], "network_timeout")
        self.assertEqual(self.db.one("SELECT status FROM content_jobs")["status"], "selected")
        event = self.db.one("SELECT created_at,message FROM events WHERE event_type='generation_deferred'")
        self.assertEqual(event["created_at"], iso(later))
        self.assertEqual(json.loads(event["message"]), {"stage": "compose", "reason": "network_timeout"})
        self.assertNotIn("private remote body", json.dumps(result) + event["message"])
        self.assertEqual(self.db.posts(["ready", "queued", "sending", "uncertain"]), [])

    def test_rank_failure_retains_collected_checkpoint(self):
        result = self.fail_stage("rank", RemoteError("untrusted", kind="dns_failed"))
        self.assertEqual(result["generation_error_code"], "dns_failed")
        self.assertEqual(self.db.one("SELECT status FROM content_jobs")["status"], "collected")

    def test_audit_failure_retains_drafts_and_never_approves_them(self):
        result = self.fail_stage("audit", RemoteError("untrusted", 503))
        self.assertEqual(result["generation_error_code"], "provider_server_error")
        self.assertEqual(self.db.one("SELECT status FROM content_jobs")["status"], "drafted")
        self.assertEqual(self.db.posts(["ready", "queued"]), [])

    def test_invalid_model_output_is_not_quality_rejection_or_success(self):
        result = self.fail_stage("audit", ContentResponseError())
        self.assertEqual(result["editorial_outcome"], "model_output_deferred")
        self.assertEqual(result["generation_error_code"], "invalid_model_output")
        row = self.db.one("SELECT status,failures FROM content_jobs")
        self.assertEqual(row["status"], "drafted")
        self.assertEqual(row["failures"], 1)

    def test_approved_inventory_still_submits_once_but_run_reports_deferred(self):
        self.seed(100)
        with patch.object(self.ai, "rank", side_effect=RemoteError("untrusted", 503)), \
                patch.object(self.buffer, "create", wraps=self.buffer.create) as create:
            result = self.pipeline.run(NOW, run_id="partial-fixture")
        create.assert_called_once()
        self.assertEqual(result["status"], "deferred")
        self.assertEqual(result["generated"], 0)
        self.assertEqual(result["submitted"], 1)
        self.assertEqual(len(self.db.posts(["queued"])), 1)
        self.assertFalse(self.db.paused()["paused"])

    def test_credentials_failure_keeps_pause_precedence_and_blocks_inventory(self):
        self.seed(100)
        with patch.object(self.ai, "rank", side_effect=RemoteError("private auth details", 401)):
            result = self.pipeline.run(NOW)
        self.assertEqual(result["status"], "paused")
        self.assertEqual(result["editorial_outcome"], "configuration_or_credentials_rejected")
        self.assertEqual(result["generation_error_code"], "configuration_or_credentials_rejected")
        self.assertEqual(result["submitted"], 0)
        self.assertTrue(self.db.paused()["paused"])

    def test_rate_limit_has_fixed_reason_and_no_inline_retry(self):
        result = self.fail_stage("compose", RemoteError("untrusted", 429, 3600))
        self.assertEqual(result["generation_error_code"], "rate_limited")

    def test_budget_gate_has_explicit_outcome_without_claiming_transport_failure(self):
        with patch.object(self.ai, "compose", side_effect=BudgetExceeded):
            result = self.pipeline.run(NOW)
        self.assertTrue(result["ai_budget_limited"])
        self.assertEqual(result["editorial_outcome"], "ai_budget_limited")
        self.assertNotIn("generation_error_code", result)
        self.assertEqual(result["submitted"], 0)

    def test_editorial_rejection_remains_a_valid_zero_post_result(self):
        audit = self.ai.audit

        def below_threshold(*args):
            return [{**review, "quality_score": self.cfg["editorial"]["min_quality_score"] - 1}
                    for review in audit(*args)]

        with patch.object(self.ai, "audit", side_effect=below_threshold):
            result = self.pipeline.run(NOW)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["editorial_outcome"], "audit_rejected")
        self.assertEqual(result["submitted"], 0)
        self.assertNotIn("generation_deferred", result)

    def test_existing_checkpoint_recovers_next_bucket_without_repeating_rank(self):
        before_hash = self.pipeline.content_config_hash()
        with patch.object(self.ai, "rank", wraps=self.ai.rank) as rank:
            with patch.object(self.ai, "compose", side_effect=RemoteError("unknown", kind="network_timeout")):
                first = self.pipeline.run(NOW, run_id="first")
            self.assertEqual(first["status"], "deferred")
            self.collector.count = 0
            second = self.pipeline.run(NOW + timedelta(hours=6), run_id="second")
            rank.assert_called_once()
        self.assertEqual(second["status"], "complete")
        self.assertEqual(second["resumed_content_stage"], "selected")
        self.assertEqual(second["submitted"], 5)
        self.assertEqual(self.pipeline.content_config_hash(), before_hash)

    def test_same_failed_run_id_cannot_be_used_to_reissue_generation(self):
        with patch.object(self.ai, "compose", side_effect=RemoteError("unknown", kind="network_timeout")) as compose:
            first = self.pipeline.run(NOW, run_id="same-run")
            second = self.pipeline.run(NOW, run_id="same-run")
        compose.assert_called_once()
        self.assertEqual(first["status"], "deferred")
        self.assertEqual(second["status"], "duplicate_task_skipped")

    def test_real_transport_keeps_one_attempt_and_unconfirmed_cost_reservation(self):
        self.cfg["ai"]["budget_limits_enabled"] = False
        http = HTTP(timeout=cli.AI_REQUEST_TIMEOUT_SECONDS, sleep=lambda _: self.fail("retry forbidden"))
        ai = OpenAI("fixture-key", http, self.db, self.cfg)
        schema = {"type": "object", "properties": {}, "required": [], "additionalProperties": False}
        with patch.object(http.opener, "open", side_effect=TimeoutError("private text")) as request:
            with self.assertRaises(RemoteError) as raised:
                ai.call("compose", "fixture", {}, schema, NOW)
        request.assert_called_once()
        self.assertEqual(request.call_args.kwargs["timeout"], 120)
        self.assertEqual(raised.exception.kind, "network_timeout")
        rows = self.db.rows("SELECT result,effective_usd,input_tokens,output_tokens FROM api_usage WHERE provider='openai'")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["result"], "reserved")
        self.assertGreater(rows[0]["effective_usd"], 0)
        self.assertIsNone(rows[0]["input_tokens"])
        self.assertIsNone(rows[0]["output_tokens"])


class ErrorCodeTests(unittest.TestCase):
    def test_unknown_or_malformed_codes_cannot_echo_external_data(self):
        for kind in (None, "private-token-in-error", {"private": "body"}, [], 123):
            with self.subTest(kind=kind):
                self.assertEqual(_generation_error_code(RemoteError("private text", kind=kind)), "network_unconfirmed")
        for status in (True, "503", None):
            self.assertEqual(_generation_error_code(RemoteError("private text", status)), "network_unconfirmed")
        self.assertEqual(_generation_error_code(RemoteError("private text", 502)), "provider_server_error")
        self.assertEqual(_generation_error_code(RemoteError("private text", 302)), "http_rejected")


class CLITimeoutTests(unittest.TestCase):
    def invoke(self, *, dry_run=False, status="deferred"):
        cfg = load()
        before = copy.deepcopy(cfg)
        db = Mock()
        db.one.return_value = {"v": 2}
        db.lock.side_effect = lambda: nullcontext(True)
        general_http, ai_http = Mock(timeout=25), Mock(timeout=120)
        result = {"status": status, "generated": 0, "submitted": 0}
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, {
                "AUTOPOST_ENABLED": "true", "DATABASE_URL": "fixture-db", "OPENAI_API_KEY": "fixture-key"
            }, clear=True))
            stack.enter_context(patch("socket.socket", side_effect=AssertionError("network forbidden")))
            stack.enter_context(patch.object(cli, "read_env"))
            stack.enter_context(patch.object(cli, "load", return_value=cfg))
            stack.enter_context(patch.object(cli, "now_utc", return_value=NOW))
            stack.enter_context(patch.object(cli, "Database", return_value=db))
            transport = stack.enter_context(patch.object(cli, "HTTP", return_value=general_http))
            ai_transport = stack.enter_context(patch.object(cli, "openai_http", return_value=ai_http))
            ai = stack.enter_context(patch.object(cli, "OpenAI"))
            sources = stack.enter_context(patch.object(cli, "Collector"))
            publisher = stack.enter_context(patch.object(cli, "publisher"))
            pipeline = stack.enter_context(patch.object(cli, "Pipeline"))
            pipeline.return_value.run.return_value = result
            output = stack.enter_context(patch.object(cli, "output"))
            code = cli.main(["run", *(["--dry-run"] if dry_run else [])])
        transport.assert_called_once_with(timeout=cfg["buffer"]["request_timeout_seconds"])
        ai_transport.assert_called_once_with(timeout=120)
        self.assertIs(ai.call_args.args[1], ai_http)
        self.assertIs(sources.call_args.args[0], general_http)
        output.assert_called_once_with(result, "reports/run.json")
        self.assertEqual(cfg, before)
        if dry_run:
            publisher.assert_not_called()
        else:
            self.assertIs(publisher.call_args.args[2], general_http)
        return code

    def test_live_worker_uses_separate_timeout_and_returns_failure_for_deferred(self):
        self.assertEqual(self.invoke(), 1)

    def test_paid_dry_run_uses_separate_timeout_and_returns_failure_for_deferred(self):
        self.assertEqual(self.invoke(dry_run=True), 1)

    def test_successful_worker_still_returns_zero(self):
        self.assertEqual(self.invoke(status="complete"), 0)


if __name__ == "__main__":
    unittest.main()
