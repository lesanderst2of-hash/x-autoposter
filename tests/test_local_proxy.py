"""Mac system-proxy fixtures and real loopback CONNECT/TLS; no external APIs."""

import contextlib
import io
import json
import os
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from test_ai_connection import KEY
from xautoposter.ai_connection import connect, diagnose
from xautoposter.cli import main
from xautoposter.config import load
from xautoposter.local_proxy import macos_proxy_port, openai_http
from xautoposter.transport import (
    HTTP, LocalOpenAIProxyConnection, LocalProxyError, PublicHTTPSConnection, PublicHTTPSHandler,
    RemoteError,
)

SYSTEM = """<dictionary> {
  HTTPEnable : 1
  HTTPPort : 33210
  HTTPProxy : 127.0.0.1
  HTTPSEnable : 1
  HTTPSPort : 33210
  HTTPSProxy : 127.0.0.1
  ProxyAutoConfigURLString : https://private.invalid/?token=must-not-log
  SOCKSEnable : 1
  SOCKSPort : 33210
  SOCKSProxy : 127.0.0.1
}
"""


class SystemProxyTests(unittest.TestCase):
    def test_actual_user_proxy_shape_selects_https_loopback_port_only(self):
        result = subprocess.CompletedProcess([], 0, SYSTEM, "private diagnostic")
        with patch("subprocess.run", return_value=result) as run:
            self.assertEqual(macos_proxy_port(), 33210)
        self.assertEqual(run.call_args.args[0], ["/usr/sbin/scutil", "--proxy"])
        self.assertEqual(run.call_args.kwargs["timeout"], 2)

    def test_bad_nonlocal_or_duplicate_system_fields_fail_closed(self):
        cases = (
            SYSTEM.replace("HTTPSProxy : 127.0.0.1", "HTTPSProxy : 10.0.0.2"),
            SYSTEM.replace("HTTPSProxy : 127.0.0.1", "HTTPSProxy : localhost"),
            SYSTEM.replace("HTTPSProxy : 127.0.0.1", "HTTPSProxy : user:pass@127.0.0.1"),
            SYSTEM.replace("HTTPSPort : 33210", "HTTPSPort : 65536"),
            SYSTEM.replace("HTTPSPort : 33210", "HTTPSPort : 0"),
            SYSTEM + "HTTPSPort : 7890\n",
        )
        for output in cases:
            with self.subTest(output_type="invalid system configuration"), patch(
                "subprocess.run", return_value=subprocess.CompletedProcess([], 0, output, "")
            ), self.assertRaises(LocalProxyError):
                macos_proxy_port()

    def test_disabled_https_proxy_does_not_inherit_environment_proxy(self):
        with patch("subprocess.run", return_value=subprocess.CompletedProcess(
            [], 0, SYSTEM.replace("HTTPSEnable : 1", "HTTPSEnable : 0"), ""
        )), patch.dict(os.environ, {"HTTPS_PROXY": "http://evil.invalid:1234"}):
            self.assertIsNone(macos_proxy_port())

    def test_detection_timeout_or_bad_exit_never_echoes_raw_output(self):
        for failure in (subprocess.TimeoutExpired(KEY, 2), OSError(KEY)):
            with patch("subprocess.run", side_effect=failure), self.assertRaises(LocalProxyError) as caught:
                macos_proxy_port()
            self.assertNotIn(KEY, str(caught.exception))
        with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 1, KEY, KEY)), self.assertRaises(LocalProxyError):
            macos_proxy_port()

    def test_factory_uses_mac_system_proxy_and_ignores_arbitrary_environment(self):
        with patch("sys.platform", "darwin"), patch.dict(os.environ, {}, clear=True), patch(
            "xautoposter.local_proxy.macos_proxy_port", return_value=33210
        ) as detect:
            transport = openai_http()
        self.assertEqual(transport.openai_proxy_port, 33210)
        detect.assert_called_once()

    def test_github_actions_never_reads_mac_proxy_or_uses_local_port(self):
        with patch("sys.platform", "darwin"), patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}), patch(
            "xautoposter.local_proxy.macos_proxy_port", side_effect=AssertionError("Mac settings")
        ):
            self.assertIsNone(openai_http().openai_proxy_port)
            with self.assertRaises(LocalProxyError):
                openai_http(local_port=33210)

    def test_explicit_direct_path_never_reads_system_proxy(self):
        with patch("sys.platform", "darwin"), patch(
            "xautoposter.local_proxy.macos_proxy_port", side_effect=AssertionError("Mac settings")
        ):
            self.assertIsNone(openai_http(direct=True).openai_proxy_port)

    def test_invalid_manual_port_rejected_before_request(self):
        for value in (True, 0, -1, 65536, "33210", None):
            if value is None:
                continue
            with self.subTest(value=value), self.assertRaises(LocalProxyError):
                HTTP(openai_proxy_port=value)

    def test_proxy_route_never_applies_to_rss_buffer_or_private_urls(self):
        handler = PublicHTTPSHandler(33210)
        with patch.object(handler, "do_open") as opened:
            handler.https_open(MagicMock(host="api.buffer.com"))
            self.assertIs(opened.call_args.args[0], PublicHTTPSConnection)
            handler.https_open(MagicMock(host="news.example.org"))
            self.assertIs(opened.call_args.args[0], PublicHTTPSConnection)
        http = HTTP(openai_proxy_port=33210)
        with patch.object(http.opener, "open") as opened, self.assertRaises(ValueError):
            http.request("https://127.0.0.1/private")
        opened.assert_not_called()

    def test_proxy_retarget_or_unverified_tls_context_rejected_before_socket(self):
        for host in ("evil.invalid", "api.openai.com.evil.invalid", "api.openai.com:8443"):
            with self.assertRaises(LocalProxyError):
                LocalOpenAIProxyConnection(host, proxy_port_value=33210)
        connection = LocalOpenAIProxyConnection(
            "api.openai.com", proxy_port_value=33210, context=ssl._create_unverified_context()
        )
        with patch("socket.socket") as sock, self.assertRaises(LocalProxyError):
            connection.connect()
        sock.assert_not_called()
        connection = LocalOpenAIProxyConnection("api.openai.com", proxy_port_value=33210)
        connection._tunnel_host = "evil.invalid"
        with patch("socket.socket") as sock, self.assertRaises(LocalProxyError):
            connection.connect()
        sock.assert_not_called()

    def test_invalid_mac_proxy_stops_before_hidden_key_input(self):
        with patch("xautoposter.ai_connection.openai_http", side_effect=LocalProxyError("proxy_settings_invalid")), patch(
            "xautoposter.ai_connection.prompt_key", side_effect=AssertionError("key input")
        ):
            result = connect(load())
        self.assertEqual(result["failure_stage"], "network_settings")
        self.assertEqual(result["error_code"], "proxy_settings_invalid")

    def test_mutating_request_proxy_failure_is_one_attempt(self):
        transport = HTTP(openai_proxy_port=33210)
        with patch("socket.socket") as sock, patch(
            "xautoposter.transport.LocalOpenAIProxyConnection._tunnel", side_effect=OSError(KEY)
        ) as tunnel, patch.object(transport, "sleep") as sleep, self.assertRaises(RemoteError) as caught:
            transport.request(
                "https://api.openai.com/v1/responses", payload={"fixture": True},
                headers={"Authorization": "Bearer " + KEY}, attempts=3,
            )
        self.assertEqual(caught.exception.kind, "proxy_tunnel_failed")
        self.assertEqual(sock.return_value.connect.call_count, 1)
        self.assertEqual(tunnel.call_count, 1)
        sleep.assert_not_called()
        self.assertNotIn(KEY, str(caught.exception))

    def test_cli_proxy_port_reaches_keyless_diagnosis_without_env(self):
        with tempfile.TemporaryDirectory() as folder, patch(
            "xautoposter.ai_connection.diagnose", return_value={"status": "https_reachable"}
        ) as diagnosed, patch("xautoposter.cli.read_env", side_effect=AssertionError("env")), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["diagnose-ai", "--proxy-port", "33210", "--report", str(Path(folder)/"r.json")]), 0)
        self.assertEqual(diagnosed.call_args.kwargs, {"proxy_port": 33210, "direct": False})


class LoopbackProxy:
    def __init__(self, cert=None, key=None, reject=False):
        self.cert, self.key, self.reject = cert, key, reject
        self.connect_bytes = b""
        self.origin_bytes = b""
        self.sni = None
        self.tls_failed = False
        self.errors = []

    def __enter__(self):
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(1)
        self.server.settimeout(5)
        self.port = self.server.getsockname()[1]
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()
        return self

    def run(self):
        try:
            raw, _ = self.server.accept()
            with raw:
                raw.settimeout(5)
                while not self.connect_bytes.endswith(b"\r\n\r\n") and len(self.connect_bytes) < 8192:
                    part = raw.recv(1)
                    if not part:
                        return
                    self.connect_bytes += part
                if self.reject:
                    raw.sendall(b"HTTP/1.1 407 Proxy Authentication Required\r\nContent-Length: 0\r\n\r\n")
                    return
                raw.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                context.load_cert_chain(str(self.cert), str(self.key))
                def server_name(sock, name, context):
                    self.sni = name
                context.set_servername_callback(server_name)
                try:
                    secured = context.wrap_socket(raw, server_side=True)
                except (ssl.SSLError, ConnectionResetError):
                    # Windows may report a peer rejecting this fixture's
                    # untrusted certificate as a TCP reset during handshake.
                    # Resets after TLS succeeds still fail fixture teardown.
                    self.tls_failed = True
                    return
                with secured:
                    while not self.origin_bytes.endswith(b"\r\n\r\n") and len(self.origin_bytes) < 8192:
                        part = secured.recv(1)
                        if not part:
                            return
                        self.origin_bytes += part
                    body = b'{"id":"gpt-6.1-sol","object":"model"}'
                    secured.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
        except Exception as error:
            self.errors.append(type(error).__name__)

    def __exit__(self, *args):
        self.thread.join(timeout=6)
        self.server.close()
        if self.thread.is_alive() or self.errors:
            raise AssertionError("Fixture proxy did not shut down cleanly: " + str(self.errors))


class LoopbackProxyFailureTests(unittest.TestCase):
    def proxy_with_raw_connection(self):
        proxy = LoopbackProxy("fixture.pem", "fixture.key")
        raw = MagicMock()
        raw.__enter__.return_value = raw
        raw.recv.side_effect = [bytes([value]) for value in b"CONNECT api.openai.com:443 HTTP/1.1\r\n\r\n"]
        proxy.server = MagicMock()
        proxy.server.accept.return_value = (raw, ("127.0.0.1", 12345))
        return proxy

    def test_reset_during_tls_handshake_records_rejected_tls(self):
        proxy = self.proxy_with_raw_connection()
        with patch("ssl.SSLContext") as context:
            context.return_value.wrap_socket.side_effect = ConnectionResetError("fixture handshake")
            proxy.run()
        self.assertTrue(proxy.tls_failed)
        self.assertEqual(proxy.errors, [])
        self.assertEqual(proxy.origin_bytes, b"")

    def test_reset_after_successful_tls_is_still_a_fixture_error(self):
        proxy = self.proxy_with_raw_connection()
        with patch("ssl.SSLContext") as context:
            secured = context.return_value.wrap_socket.return_value
            secured.__enter__.return_value = secured
            secured.recv.side_effect = ConnectionResetError("fixture application read")
            proxy.run()
        self.assertFalse(proxy.tls_failed)
        self.assertEqual(proxy.errors, ["ConnectionResetError"])


@unittest.skipUnless(shutil.which("openssl"), "openssl required for real loopback TLS fixture")
class LoopbackTLSProxyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temp.name)
        for name, domain in (("official", "api.openai.com"), ("wrong", "other.example.org")):
            subprocess.run([
                "openssl", "req", "-x509", "-nodes", "-newkey", "rsa:2048", "-days", "1",
                "-keyout", str(cls.root/(name+".key")), "-out", str(cls.root/(name+".pem")),
                "-subj", "/CN="+domain, "-addext", "subjectAltName=DNS:"+domain,
            ], check=True, capture_output=True, timeout=15)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def transport(self, port, trusted_cert=None):
        transport = HTTP(timeout=3, openai_proxy_port=port)
        if trusted_cert:
            context = ssl.create_default_context(cafile=str(trusted_cert))
            for handler in transport.opener.handlers:
                if isinstance(handler, PublicHTTPSHandler):
                    handler._context = context  # Trust ONLY a generated fixture CA in this test.
        return transport

    def test_real_connect_tls_model_auth_no_key_in_plaintext_tunnel(self):
        cert, key = self.root/"official.pem", self.root/"official.key"
        with LoopbackProxy(cert, key) as proxy, tempfile.TemporaryDirectory() as directory:
            with patch("socket.getaddrinfo", side_effect=AssertionError("no direct DNS")):
                result = connect(load(), Path(directory)/".env", self.transport(proxy.port, cert), lambda: KEY)
        self.assertEqual(result["status"], "connected_readonly")
        self.assertTrue(proxy.connect_bytes.startswith(b"CONNECT api.openai.com:443 HTTP/1."))
        self.assertNotIn(KEY.encode(), proxy.connect_bytes)
        self.assertNotIn(b"Authorization", proxy.connect_bytes)
        self.assertEqual(proxy.sni, "api.openai.com")
        self.assertIn(("Authorization: Bearer " + KEY).encode(), proxy.origin_bytes)
        self.assertIn(b"GET /v1/models/gpt-6.1-sol", proxy.origin_bytes)
        self.assertNotIn(KEY, json.dumps(result))

    def test_untrusted_or_wrong_hostname_certificate_never_sends_key(self):
        cases = (("official", None), ("wrong", self.root/"wrong.pem"))
        for name, trusted in cases:
            with self.subTest(certificate=name), LoopbackProxy(self.root/(name+".pem"), self.root/(name+".key")) as proxy, tempfile.TemporaryDirectory() as directory:
                with patch("socket.getaddrinfo", side_effect=AssertionError("no direct fallback")):
                    result = connect(load(), Path(directory)/".env", self.transport(proxy.port, trusted), lambda: KEY)
                self.assertEqual(result["error_code"], "tls_certificate")
                self.assertFalse(result["key_saved"])
            self.assertTrue(proxy.tls_failed)
            self.assertEqual(proxy.origin_bytes, b"")
            self.assertNotIn(KEY.encode(), proxy.connect_bytes)

    def test_proxy_tunnel_rejection_does_not_send_auth_or_fall_back(self):
        with LoopbackProxy(reject=True) as proxy, tempfile.TemporaryDirectory() as directory:
            with patch("socket.getaddrinfo", side_effect=AssertionError("no direct fallback")):
                result = connect(load(), Path(directory)/".env", self.transport(proxy.port), lambda: KEY)
        self.assertEqual(result["error_code"], "proxy_tunnel_failed")
        self.assertFalse(result["authentication_verified"])
        self.assertNotIn(KEY.encode(), proxy.connect_bytes)
        self.assertEqual(proxy.origin_bytes, b"")

    def test_real_keyless_diagnosis_uses_same_local_tunnel(self):
        cert, key = self.root/"official.pem", self.root/"official.key"
        with LoopbackProxy(cert, key) as proxy, tempfile.TemporaryDirectory() as directory:
            with patch("socket.getaddrinfo", side_effect=AssertionError("no direct DNS")):
                result = diagnose(load(), directory=directory, http=self.transport(proxy.port, cert))
        self.assertEqual(result["status"], "https_reachable")
        self.assertEqual(result["route"]["mode"], "local_http_proxy")
        self.assertNotIn(b"Authorization", proxy.origin_bytes)
        self.assertFalse(result["authentication_verified"])

    def test_stopped_local_proxy_fails_without_direct_fallback(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        # Keep the bound, non-listening port so another process cannot grab it.
        try:
            with tempfile.TemporaryDirectory() as directory, patch(
                "socket.getaddrinfo", side_effect=AssertionError("no direct fallback")
            ):
                result = diagnose(load(), directory=directory, http=self.transport(port))
        finally:
            sock.close()
        self.assertEqual(result["error_code"], "proxy_unreachable")

