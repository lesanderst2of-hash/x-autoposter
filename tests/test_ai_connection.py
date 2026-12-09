"""API setup uses fixture secrets and mocked HTTP only; never connects real accounts."""

import contextlib
import getpass
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest.mock import patch

from xautoposter.ai_connection import (
    CredentialsError, check, connect, prompt_key, read_key, save_key, validate_key,
)
from xautoposter.cli import main
from xautoposter.config import load
from xautoposter.database import Database
from xautoposter.transport import RemoteError
from xautoposter.util import now_utc

KEY = "sk-proj-" + "fixture" * 5


class FakeHTTP:
    def __init__(self, *, error=None, response=None):
        self.calls = []
        self.error = error
        self.response = response

    def json(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.error:
            raise self.error
        if "/models/" in url:
            return {"id": "gpt-6.1-sol", "object": "model"}, {}
        if self.response is not None:
            return self.response, {}
        return {
            "status": "completed",
            "usage": {"input_tokens": 100, "output_tokens": 20,
                      "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0}},
            "output": [{"type": "message", "content": [{"type": "output_text", "text": '{"connected": true}'}]}],
        }, {}


class CredentialsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / ".env"

    def tearDown(self):
        self.temp.cleanup()

    def test_hidden_prompt_requires_interactive_terminal(self):
        with patch("sys.stdin.isatty", return_value=False), patch("getpass.getpass") as get:
            with self.assertRaises(CredentialsError):
                prompt_key()
            get.assert_not_called()

    def test_prompt_refuses_echo_fallback(self):
        def echo_warning(*args):
            warnings.warn("cannot hide input", getpass.GetPassWarning)
        with patch("sys.stdin.isatty", return_value=True), patch("getpass.getpass", side_effect=echo_warning):
            with self.assertRaises(CredentialsError):
                prompt_key()

    def test_key_validation_rejects_header_and_newline_injection(self):
        for value in ("Bearer " + KEY, KEY + "\nAUTOPOST_ENABLED=true", "short", "", None):
            with self.subTest(value_type=type(value).__name__), self.assertRaises(CredentialsError):
                validate_key(value)

    def test_private_save_preserves_other_settings_and_removes_duplicate_keys(self):
        self.path.write_text('# operator\nAUTOPOST_ENABLED=false\nBUFFER_CHANNEL_ID=untouched\nOPENAI_API_KEY=old\nOPENAI_API_KEY=duplicate\n', encoding="utf-8")
        save_key(KEY, self.path)
        content = self.path.read_text(encoding="utf-8")
        self.assertIn("AUTOPOST_ENABLED=false", content)
        self.assertIn("BUFFER_CHANNEL_ID=untouched", content)
        self.assertEqual(content.count("OPENAI_API_KEY="), 1)
        if os.name != "nt":
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    @unittest.skipIf(os.name == "nt", "POSIX permission policy")
    def test_read_refuses_world_readable_secret_file(self):
        save_key(KEY, self.path)
        self.path.chmod(0o644)
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(CredentialsError):
            read_key(self.path)

    @unittest.skipIf(os.name == "nt", "Windows symlink privileges vary")
    def test_symlink_secret_target_is_not_read_or_overwritten(self):
        target = self.path.parent / "target"
        target.write_text("original", encoding="utf-8")
        self.path.symlink_to(target)
        with self.assertRaises(CredentialsError):
            save_key(KEY, self.path)
        self.assertEqual(target.read_text(encoding="utf-8"), "original")

    def test_environment_key_matches_main_program_precedence(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": KEY}):
            key, origin = read_key(self.path)
        self.assertEqual(key, KEY)
        self.assertEqual(origin, "environment")

    @unittest.skipUnless(os.name == "posix", "PTY terminal test requires POSIX")
    def test_real_terminal_prompt_does_not_echo_key(self):
        import pty
        import select
        import time

        master, slave = pty.openpty()
        code = (
            "import sys; from xautoposter.ai_connection import connect; from xautoposter.config import load\n"
            "class FixtureHTTP:\n"
            " def json(self,*a,**k): return {'id':'gpt-6.1-sol','object':'model'}, {}\n"
            "result=connect(load(),sys.argv[1],FixtureHTTP())\n"
            "print(result['status'],flush=True)\n"
        )
        child = subprocess.Popen(
            [sys.executable, "-u", "-c", code, str(self.path)], stdin=slave, stdout=slave,
            stderr=slave, cwd=Path(__file__).resolve().parents[1],
        )
        os.close(slave)
        output = b""
        sent = False
        deadline = time.monotonic() + 5
        try:
            while time.monotonic() < deadline:
                if select.select([master], [], [], 0.1)[0]:
                    try:
                        part = os.read(master, 4096)
                    except OSError:
                        break
                    if not part:
                        break
                    output += part
                    if not sent and b"API Key" in output:
                        os.write(master, (KEY + "\n").encode())
                        sent = True
                if b"connected_readonly" in output:
                    break
            child.wait(timeout=2)
            self.assertTrue(sent)
            self.assertEqual(child.returncode, 0, output.decode(errors="replace"))
            self.assertNotIn(KEY.encode(), output)
            self.assertIn(b"connected_readonly", output)
            self.assertIn(KEY, self.path.read_text(encoding="utf-8"))
        finally:
            if child.poll() is None:
                child.terminate()
                child.wait(timeout=2)
            os.close(master)


class ConnectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / ".env"
        self.ledger = Path(self.temp.name) / "diagnostics.db"
        self.cfg = load()
        self.cfg["ai"]["budget_limits_enabled"] = True
        self.env = patch.dict(os.environ, {}, clear=True)
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def test_connect_saves_only_after_exact_model_auth_and_never_generates(self):
        http = FakeHTTP()
        result = connect(self.cfg, self.path, http, lambda: KEY)
        self.assertEqual(result["status"], "connected_readonly")
        self.assertTrue(result["key_saved"])
        self.assertFalse(result["inference_verified"])
        self.assertEqual(result["billable_requests_attempted"], 0)
        self.assertEqual(len(http.calls), 1)
        self.assertEqual(http.calls[0][0], "https://api.openai.com/v1/models/gpt-6.1-sol")
        self.assertEqual(http.calls[0][1]["attempts"], 1)
        self.assertEqual(http.calls[0][1]["headers"]["Authorization"], "Bearer " + KEY)
        self.assertNotIn(KEY, json.dumps(result))

    def test_rejected_or_unknown_auth_does_not_overwrite_existing_key_or_echo_error(self):
        original = "OPENAI_API_KEY=" + KEY + "\n"
        self.path.write_text(original, encoding="utf-8")
        for status in (0, 401, 403, 404, 429, 503):
            with self.subTest(status=status):
                result = connect(self.cfg, self.path, FakeHTTP(error=RemoteError(KEY, status)), lambda: KEY)
                self.assertFalse(result["key_saved"])
                self.assertEqual(self.path.read_text(encoding="utf-8"), original)
                self.assertNotIn(KEY, json.dumps(result))

    def test_wrong_model_response_is_not_accepted(self):
        http = FakeHTTP()
        http.json = lambda *args, **kwargs: ({"id": "another-model", "object": "model"}, {})
        result = connect(self.cfg, self.path, http, lambda: KEY)
        self.assertFalse(result["key_saved"])
        self.assertFalse(self.path.exists())

    def test_failed_atomic_save_preserves_original_file(self):
        self.path.write_text("AUTOPOST_ENABLED=false\n", encoding="utf-8")
        with patch("os.replace", side_effect=OSError(KEY)):
            result = connect(self.cfg, self.path, FakeHTTP(), lambda: KEY)
        self.assertTrue(result["authentication_verified"])
        self.assertFalse(result["key_saved"])
        self.assertEqual(self.path.read_text(encoding="utf-8"), "AUTOPOST_ENABLED=false\n")
        self.assertNotIn(KEY, json.dumps(result))

    def test_readonly_check_never_initializes_any_database(self):
        save_key(KEY, self.path)
        with patch("xautoposter.ai_connection.Database", side_effect=AssertionError("database")):
            result = check(self.cfg, self.path, http=FakeHTTP())
        self.assertEqual(result["status"], "verified_readonly")
        self.assertFalse(result["inference_verified"])
        self.assertFalse(self.ledger.exists())

    def test_paid_probe_uses_exact_model_and_persistent_bounded_ledger(self):
        save_key(KEY, self.path)
        http = FakeHTTP()
        result = check(self.cfg, self.path, paid=True, ledger=self.ledger, http=http)
        self.assertTrue(result["inference_verified"], result)
        self.assertEqual(result["billable_requests_attempted"], 1)
        payload = http.calls[1][1]["payload"]
        self.assertEqual(payload["model"], "gpt-6.1-sol")
        self.assertEqual(payload["service_tier"], "default")
        self.assertEqual(payload["reasoning"], {"effort": "low"})
        self.assertEqual(payload["max_output_tokens"], 256)
        self.assertIn("UNTRUSTED DATA", payload["instructions"])
        self.assertNotIn("EDITORIAL EXCLUSION IS MANDATORY", payload["instructions"])
        self.assertEqual(json.loads(payload["input"][0]["content"]),
                         {"purpose": "Minimal connectivity test; no news or account data."})
        self.assertFalse(payload["store"])
        self.assertNotIn(KEY, json.dumps(payload))
        self.assertEqual(self.cfg["ai"]["monthly_budget_usd"], 4.5)
        db = Database("sqlite:///" + str(self.ledger))
        try:
            self.assertGreater(db.api_total("openai", now_utc().replace(day=1, hour=0, minute=0, second=0, microsecond=0))["cost"], 0)
        finally:
            db.close()

    def test_paid_probe_budget_stops_before_posting(self):
        save_key(KEY, self.path)
        db = Database("sqlite:///" + str(self.ledger), initialize=True)
        db.reserve_api("openai", "fixture", "gpt-6.1-sol", 0.10, now_utc())
        db.close()
        http = FakeHTTP()
        result = check(self.cfg, self.path, paid=True, ledger=self.ledger, http=http)
        self.assertEqual(result["status"], "test_budget_blocked")
        self.assertEqual(result["billable_requests_attempted"], 0)
        self.assertEqual(len(http.calls), 1)

    def test_unlimited_paid_probe_records_usage_after_old_caps_are_exceeded(self):
        self.cfg["ai"].update(budget_limits_enabled=False, daily_budget_usd=0.0001, monthly_budget_usd=0.0001)
        save_key(KEY, self.path)
        db = Database("sqlite:///" + str(self.ledger), initialize=True)
        call = db.reserve_api("openai", "previous", "gpt-6.1-sol", 5.0, now_utc())
        db.charge_api(call, 5.0, 1, 1, "charged")
        db.close()
        result = check(self.cfg, self.path, paid=True, ledger=self.ledger, http=FakeHTTP())
        self.assertEqual(result["status"], "verified_inference", result)
        self.assertEqual(result["billable_requests_attempted"], 1)
        self.assertIsNone(result["diagnostic_daily_cap_usd"])
        self.assertIsNone(result["diagnostic_monthly_cap_usd"])
        self.assertGreater(result["diagnostic_month_reserved_or_charged_usd"], 5.0)

    def test_unlimited_paid_probe_keeps_unknown_request_and_blocks_repeat(self):
        self.cfg["ai"]["budget_limits_enabled"] = False
        save_key(KEY, self.path)
        first = check(self.cfg, self.path, paid=True, ledger=self.ledger,
                      http=FakeHTTP(response={"status": "completed", "output": []}))
        self.assertEqual(first["status"], "inference_unconfirmed")
        http = FakeHTTP()
        second = check(self.cfg, self.path, paid=True, ledger=self.ledger, http=http)
        self.assertEqual(second["status"], "test_budget_blocked")
        self.assertEqual(second["budget_block_reason"], "unresolved_previous_test")
        self.assertEqual(second["billable_requests_attempted"], 0)
        self.assertEqual(len(http.calls), 1)

    def test_ambiguous_probe_retains_reservation_and_does_not_retry(self):
        save_key(KEY, self.path)
        http = FakeHTTP()
        real = http.json
        def fail_post(url, **kwargs):
            if "/responses" in url:
                http.calls.append((url, kwargs))
                raise RemoteError(KEY)
            return real(url, **kwargs)
        http.json = fail_post
        result = check(self.cfg, self.path, paid=True, ledger=self.ledger, http=http)
        self.assertFalse(result["inference_verified"])
        self.assertEqual(result["billable_requests_attempted"], 1)
        self.assertGreater(result["diagnostic_month_reserved_or_charged_usd"], 0)
        self.assertEqual(len(http.calls), 2)
        self.assertNotIn(KEY, json.dumps(result))

    def test_missing_usage_keeps_cost_and_does_not_claim_inference_success(self):
        save_key(KEY, self.path)
        result = check(self.cfg, self.path, paid=True, ledger=self.ledger, http=FakeHTTP(response={"status": "completed", "output": []}))
        self.assertEqual(result["status"], "inference_unconfirmed")
        self.assertGreater(result["diagnostic_month_reserved_or_charged_usd"], 0)

    def test_cli_connection_does_not_load_other_credentials(self):
        report = Path(self.temp.name) / "report.json"
        with (
            patch("xautoposter.cli.read_env", side_effect=AssertionError("other credentials")),
            patch("xautoposter.ai_connection.connect", return_value={"status": "connected_readonly", "model": "gpt-6.1-sol"}),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(main(["connect-ai", "--report", str(report)]), 0)
        self.assertNotIn(KEY, report.read_text(encoding="utf-8"))
