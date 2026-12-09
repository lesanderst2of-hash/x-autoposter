"""Reproduce Mac connection failure categories with fixtures; no live API calls."""

import contextlib
import errno
import http.client
import io
import json
import os
import runpy
import socket
import ssl
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

from test_ai_connection import FakeHTTP, KEY
from xautoposter.ai_connection import base_result, check, connect, diagnose
from xautoposter.cli import main
from xautoposter.config import load
from xautoposter.transport import HTTP, PublicHTTPSConnection, RemoteError


class DiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / ".env"
        self.cfg = load()

    def tearDown(self):
        self.temp.cleanup()

    def test_raw_and_url_wrapped_network_errors_have_safe_codes(self):
        cases = [
            (ssl.SSLCertVerificationError(1, KEY), "tls_certificate"),
            (ssl.SSLError(1, KEY), "tls_handshake"),
            (socket.gaierror(-2, KEY), "dns_failed"),
            (TimeoutError(KEY), "network_timeout"),
            (ConnectionRefusedError(KEY), "connection_refused"),
            (http.client.BadStatusLine(KEY), "http_protocol"),
            (OSError(KEY), "network_unconfirmed"),
        ]
        for failure, code in cases:
            for wrapped in (failure, urllib.error.URLError(failure)):
                with self.subTest(code=code, wrapped=type(wrapped).__name__):
                    transport = HTTP(sleep=lambda seconds: None)
                    with patch.object(transport.opener, "open", side_effect=wrapped) as opened:
                        result = connect(self.cfg, self.path, transport, lambda: KEY)
                    self.assertEqual(result["error_code"], code)
                    self.assertEqual(result["failure_stage"], "model_verification")
                    self.assertFalse(result["key_saved"])
                    self.assertFalse(self.path.exists())
                    self.assertEqual(opened.call_count, 1)
                    self.assertNotIn(KEY, json.dumps(result))

    def test_fake_ip_dns_matches_transport_used_by_real_connection(self):
        # Benchmark/private DNS responses must stay blocked; no proxy/private route fallback.
        address = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.10", 443))]
        with patch("socket.getaddrinfo", return_value=address), patch("socket.socket") as sock:
            result = connect(self.cfg, self.path, HTTP(), lambda: KEY)
        self.assertEqual(result["error_code"], "non_public_dns")
        self.assertFalse(result["authentication_verified"])
        self.assertFalse(self.path.exists())
        sock.assert_not_called()
        self.assertNotIn("198.18.0.10", json.dumps(result))
        self.assertNotIn(KEY, json.dumps(result))

    def test_certificate_failure_is_not_hidden_by_another_ip_timeout(self):
        addresses = [(2, 1, 6, "", ("93.184.216.34", 443)),
                     (2, 1, 6, "", ("93.184.216.35", 443))]
        connection = PublicHTTPSConnection("api.openai.com", timeout=3)
        connection._context = MagicMock()
        connection._context.wrap_socket.side_effect = ssl.SSLCertVerificationError(1, KEY)
        with patch("socket.getaddrinfo", return_value=addresses), patch("socket.socket") as factory:
            with self.assertRaises(ssl.SSLCertVerificationError):
                connection.connect()
        self.assertEqual(factory.call_count, 1)
        factory.return_value.close.assert_called_once()

    def test_certificate_error_never_consumes_safe_read_retries(self):
        http = HTTP()
        with patch.object(http.opener, "open", side_effect=urllib.error.URLError(
            ssl.SSLCertVerificationError(1, KEY)
        )) as opened, patch.object(http, "sleep") as sleep:
            with self.assertRaises(RemoteError) as caught:
                http.request("https://api.openai.com/v1/models/gpt-6.1-sol", safe_read=True)
        self.assertEqual(caught.exception.kind, "tls_certificate")
        self.assertEqual(opened.call_count, 1)
        sleep.assert_not_called()

    def test_save_failures_distinguish_auth_success_and_keep_old_file(self):
        self.path.write_text("AUTOPOST_ENABLED=false\n", encoding="utf-8")
        for failure, code in (
            (PermissionError(errno.EACCES, KEY), "local_permission"),
            (OSError(errno.EROFS, KEY), "local_permission"),
            (OSError(errno.ENOSPC, KEY), "local_disk_full"),
            (OSError(KEY), "credential_file_error"),
        ):
            with self.subTest(code=code), patch("xautoposter.ai_connection.save_key", side_effect=failure):
                result = connect(self.cfg, self.path, FakeHTTP(), lambda: KEY)
            self.assertEqual(result["error_code"], code)
            self.assertEqual(result["failure_stage"], "credential_save")
            self.assertTrue(result["authentication_verified"])
            self.assertFalse(result["key_saved"])
            self.assertEqual(self.path.read_text(encoding="utf-8"), "AUTOPOST_ENABLED=false\n")
            self.assertNotIn(KEY, json.dumps(result))

    def test_keyless_diagnosis_never_reads_credentials_or_sends_auth(self):
        http = MagicMock()
        http.request.side_effect = RemoteError(KEY, 401)
        self.path.write_text(KEY, encoding="utf-8")
        before = self.path.read_bytes()
        with (
            patch.dict(os.environ, {"OPENAI_API_KEY": KEY, "HTTPS_PROXY": "http://secret:password@proxy.invalid"}),
            patch("xautoposter.ai_connection.env_lines", side_effect=AssertionError("secret file")),
            patch("xautoposter.ai_connection.read_key", side_effect=AssertionError("key")),
            patch("xautoposter.ai_connection.prompt_key", side_effect=AssertionError("prompt")),
            patch("xautoposter.ai_connection.Database", side_effect=AssertionError("database")),
        ):
            result = diagnose(self.cfg, directory=self.temp.name, http=http)
        self.assertEqual(result["status"], "https_reachable")
        self.assertEqual(result["http_status"], 401)
        self.assertTrue(result["directory_writable"])
        self.assertFalse(result["authentication_verified"])
        self.assertFalse(result["credentials_read"])
        self.assertFalse(result["authentication_sent"])
        self.assertEqual(result["billable_requests_attempted"], 0)
        self.assertEqual(http.request.call_count, 1)
        self.assertEqual(http.request.call_args.kwargs, {"safe_read": True, "attempts": 1})
        self.assertEqual(self.path.read_bytes(), before)
        self.assertNotIn(KEY, json.dumps(result))
        self.assertNotIn("password@proxy", json.dumps(result))

    def test_keyless_network_failures_preserve_classification(self):
        http = MagicMock()
        http.request.side_effect = RemoteError(KEY, kind="tls_certificate")
        result = diagnose(self.cfg, directory=self.temp.name, http=http)
        self.assertEqual(result["status"], "diagnostic_failed")
        self.assertEqual(result["error_code"], "tls_certificate")
        self.assertFalse(result["https_response_received"])
        self.assertNotIn(KEY, json.dumps(result))

    def test_invalid_json_is_distinct_from_credentials_and_never_echoes_body(self):
        http = HTTP()
        with patch.object(http, "request", return_value=(KEY.encode(), {})):
            result = connect(self.cfg, self.path, http, lambda: KEY)
        self.assertEqual(result["error_code"], "invalid_json")
        self.assertFalse(result["authentication_verified"])
        self.assertNotIn(KEY, json.dumps(result))

    def test_unwritable_directory_stops_diagnosis_before_network(self):
        http = MagicMock()
        with patch("tempfile.TemporaryFile", side_effect=PermissionError(errno.EACCES, KEY)):
            result = diagnose(self.cfg, directory=self.temp.name, http=http)
        self.assertEqual(result["error_code"], "local_permission")
        self.assertEqual(result["failure_stage"], "directory_write_check")
        http.request.assert_not_called()
        self.assertNotIn(KEY, json.dumps(result))

    def test_check_missing_key_cannot_be_misreported_as_a_network_failure(self):
        with patch.dict(os.environ, {}, clear=True):
            result = check(self.cfg, self.path, http=FakeHTTP())
        self.assertEqual(result["error_code"], "credentials_invalid")
        self.assertEqual(result["failure_stage"], "credential_read")

    def test_cli_keyless_diagnosis_does_not_load_env(self):
        report = Path(self.temp.name) / "safe-report.json"
        with (
            patch("xautoposter.cli.read_env", side_effect=AssertionError("env")),
            patch("xautoposter.ai_connection.diagnose", return_value={"status": "https_reachable"}),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(main(["diagnose-ai", "--report", str(report)]), 0)
        self.assertEqual(json.loads(report.read_text(encoding="utf-8")), {"status": "https_reachable"})

    def test_report_save_failure_does_not_reverse_successful_connection(self):
        result = base_result(self.cfg)
        result.update(status="connected_readonly", key_saved=True,
                      authentication_verified=True, message="fixture connection verified")
        script = Path(__file__).resolve().parents[1] / "scripts/connect_ai.py"
        before = Path.cwd()
        out = io.StringIO()
        try:
            with (
                patch.object(sys, "argv", [str(script)]),
                patch("xautoposter.ai_connection.connect", return_value=result),
                patch("xautoposter.security.atomic_write", side_effect=PermissionError(KEY)),
                contextlib.redirect_stdout(out),
                self.assertRaises(SystemExit) as exited,
            ):
                runpy.run_path(str(script), run_name="__main__")
        finally:
            os.chdir(before)
        self.assertEqual(exited.exception.code, 0)
        self.assertIn("connected_readonly", out.getvalue())
        self.assertIn("报告无法保存", out.getvalue())
        self.assertNotIn(KEY, out.getvalue())

    def test_mac_helper_diagnostic_mode_does_not_invoke_connection(self):
        result = base_result(self.cfg)
        result.update(status="https_reachable", https_response_received=True,
                      http_status=401, message="fixture HTTPS reached")
        script = Path(__file__).resolve().parents[1] / "scripts/connect_ai.py"
        before = Path.cwd()
        out = io.StringIO()
        try:
            with (
                patch.object(sys, "argv", [str(script), "--diagnose"]),
                patch("xautoposter.ai_connection.connect", side_effect=AssertionError("credential input")),
                patch("xautoposter.ai_connection.diagnose", return_value=result),
                patch("xautoposter.security.atomic_write") as written,
                contextlib.redirect_stdout(out),
                self.assertRaises(SystemExit) as exited,
            ):
                runpy.run_path(str(script), run_name="__main__")
        finally:
            os.chdir(before)
        self.assertEqual(exited.exception.code, 0)
        self.assertEqual(written.call_args.args[0].name, "ai-network.json")
        self.assertIn("https_reachable", out.getvalue())
        self.assertNotIn(KEY, out.getvalue())

