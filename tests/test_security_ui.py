"""Real loopback HTTP tests and mocked outbound security; no account access."""

import http.client
import json
import os
import socket
import tempfile
import threading
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

from test_system import NOW
from xautoposter.collectors import Collector, parse_rss
from xautoposter.config import load, validate
from xautoposter.dashboard import Console, ConsoleServer, Conflict
from xautoposter.database import Database
from xautoposter.demo import news_fixtures
from xautoposter.security import atomic_write, public_addresses, public_url, redact, sensitive
from xautoposter.transport import HTTP, PublicHTTPSConnection, PublicHTTPSHandler
from xautoposter.planning import simulate

PUBLIC = [(2, 1, 6, "", ("93.184.216.34", 443))]


class SecurityTests(unittest.TestCase):
    def test_offline_failures_do_not_resolve_or_send_environment_webhooks(self):
        with (
            patch.dict(os.environ, {"ALERT_WEBHOOK_URL": "https://example.org/operator"}),
            patch("socket.getaddrinfo", side_effect=AssertionError("offline DNS")) as dns,
        ):
            result = simulate(load(), 1, "ambiguous_delivery")
        dns.assert_not_called()
        self.assertGreater(result["paused_runs"], 0)

    def test_private_credential_and_malformed_urls_blocked(self):
        for value in (
            "http://example.org",
            "https://127.0.0.1",
            "https://169.254.169.254/latest",
            "https://[::1]/",
            "https://user:pass@example.org",
            "https://example.org:8080",
            "https://example.org/a\nb",
            "https://example.org\\@evil.org",
            "https://localhost",
            "https://example.org/path?access_token=sensitive",
            "https://example.org./",
        ):
            with self.subTest(url=value), self.assertRaises(ValueError):
                public_url(value)
        self.assertEqual(
            public_url("https://feed.example.org/rss", ["example.org"]), "feed.example.org"
        )
        with self.assertRaises(ValueError):
            public_url("https://example.org.evil.org", ["example.org"])

    def test_mixed_dns_answer_fails_closed(self):
        with patch("socket.getaddrinfo", return_value=PUBLIC + [(2, 1, 6, "", ("127.0.0.1", 443))]):
            with self.assertRaises(ValueError):
                public_addresses("example.org")

    def test_connect_uses_single_checked_resolution_and_original_tls_hostname(self):
        connection = PublicHTTPSConnection("example.org", timeout=3)
        sock = MagicMock()
        tls = MagicMock()
        connection._context = tls
        with patch(
            "socket.getaddrinfo", side_effect=[PUBLIC, [(2, 1, 6, "", ("127.0.0.1", 443))]]
        ) as dns:
            with patch("socket.socket", return_value=sock):
                connection.connect()
        self.assertEqual(dns.call_count, 1)
        sock.connect.assert_called_once_with(("93.184.216.34", 443))
        tls.wrap_socket.assert_called_once_with(sock, server_hostname="example.org")

    def test_private_dns_never_opens_socket(self):
        with patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("10.0.0.1", 443))]):
            with patch("socket.socket") as sock, self.assertRaises(ValueError):
                PublicHTTPSConnection("example.org", timeout=3).connect()
            sock.assert_not_called()

    def test_handler_compatible_with_python312_without_removed_keyword(self):
        handler = PublicHTTPSHandler()
        with patch.object(handler, "do_open") as opened:
            handler.https_open(MagicMock())
        self.assertNotIn("check_hostname", opened.call_args.kwargs)

    def test_transport_refuses_plain_http_before_opener(self):
        http = HTTP()
        with patch.object(http.opener, "open") as opened, self.assertRaises(ValueError):
            http.request("http://example.org")
        opened.assert_not_called()

    def test_environment_proxy_is_not_installed(self):
        with patch.dict(os.environ, {"HTTPS_PROXY": "http://127.0.0.1:1234"}):
            http = HTTP()
        self.assertFalse(any(getattr(h, "proxies", None) for h in http.opener.handlers))

    def test_utf16_entity_payload_blocked(self):
        body = '<?xml version="1.0"?><!DOCTYPE rss [<!ENTITY x "payload">]><rss>&x;</rss>'.encode(
            "utf-16"
        )
        with self.assertRaises((ValueError, UnicodeError)):
            parse_rss(body)

    def test_rss_items_bounded(self):
        body = (
            "<rss><channel>" + "<item><title>T</title></item>" * 200 + "</channel></rss>"
        ).encode()
        self.assertEqual(len(parse_rss(body, limit=3)), 3)

    def test_logs_redact_credentials_and_control_characters(self):
        key = "unit-test-private-token-value"
        with patch.dict(os.environ, {"OPENAI_API_KEY": key}):
            message = redact(key + "\npostgresql://user:pass@example.org/db ?token=private")
        self.assertNotIn(key, message)
        self.assertNotIn("user:pass", message)
        self.assertNotIn("token=private", message)
        self.assertNotIn("\n", message)

    def test_atomic_write_preserves_previous_file_on_failed_replace(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "settings.json"
            path.write_text("original")
            with (
                patch("os.replace", side_effect=OSError("write failed")),
                self.assertRaises(OSError),
            ):
                atomic_write(path, "new")
            self.assertEqual(path.read_text(), "original")
            self.assertEqual(len(list(Path(temp).iterdir())), 1)

    def test_config_rejects_source_access_to_core_credentials(self):
        cfg = load()
        src = {
            "id": "api",
            "kind": "json",
            "enabled": True,
            "url": "https://example.org/api",
            "allowed_domains": ["example.org"],
            "trust": 0.9,
            "primary": True,
            "fields": {"title": "t", "url": "u", "summary": "s", "published_at": "d"},
            "token_env": "OPENAI_API_KEY",
        }
        cfg["sources"] = [src]
        with self.assertRaises(ValueError):
            validate(cfg)
        src["token_env"] = "SOURCE_NEWS_TOKEN"
        validate(cfg)

    def test_secret_like_source_text_rejected(self):
        cfg = load()
        collector = Collector(None, cfg)
        item = news_fixtures(NOW)[0]
        item["summary"] = "A sensitive key: " + "sk-" + "x" * 30
        source = {"id": "s", "allowed_domains": ["fixture.example"], "trust": 0.9}
        self.assertTrue(sensitive(item))
        self.assertIsNone(collector.convert(source, item, NOW))

    def test_concurrent_sources_overlap_and_merge_in_configuration_order(self):
        cfg = load()
        cfg["sources"] = [
            {
                "id": str(i),
                "kind": "fixture",
                "enabled": True,
                "url": "https://example.org/feed",
                "allowed_domains": ["example.org"],
                "trust": 0.9,
            }
            for i in range(3)
        ]
        barrier = threading.Barrier(3)
        collector = Collector(None, cfg)

        def fetch(source):
            barrier.wait(timeout=2)
            return [
                {
                    "title": source["id"],
                    "url": "https://example.org/" + source["id"],
                    "summary": "Useful detail from a synthetic source for the concurrency test.",
                    "published_at": NOW.isoformat(),
                }
            ]

        collector.register("fixture", fetch)
        with patch("xautoposter.collectors.validate_url"):
            news = collector.collect(NOW)
        self.assertEqual([n["source_id"] for n in news], ["0", "1", "2"])
        self.assertEqual(collector.errors, [])


class ConsoleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "settings.json"
        self.path.write_text(json.dumps(load(), ensure_ascii=False))
        self.console = Console(self.path)

    def tearDown(self):
        self.console.close()
        self.temp.cleanup()

    def test_config_revision_prevents_lost_updates(self):
        original = self.console.overview()
        self.console.save(original["revision"], {"schedule": {"daily_target": 15}})
        with self.assertRaises(Conflict):
            self.console.save(original["revision"], {"schedule": {"daily_target": 10}})
        self.assertEqual(load(self.path)["schedule"]["daily_target"], 15)

    def test_random_schedule_preview_matches_worker_dates_and_can_switch_mode(self):
        from zoneinfo import ZoneInfo
        from xautoposter.scheduling import daily_quiet_window, daily_slots
        cfg = load(self.path)
        cfg["schedule"].update(mode="random_daily", random_seed="c" * 64, daily_target=15)
        self.path.write_text(json.dumps(cfg, ensure_ascii=False))
        with patch("xautoposter.dashboard.now_utc", return_value=NOW):
            original = self.console.overview()
            preview = original["schedule_preview"]
            today = NOW.astimezone(ZoneInfo(cfg["schedule"]["timezone"])).date()
            self.assertEqual(preview["mode"], "random_daily")
            self.assertEqual(preview["days"][0], {
                "date": str(today), "slots": daily_slots(today, cfg),
                "quiet_window": daily_quiet_window(today, cfg),
            })
            self.assertEqual(preview["days"][1]["slots"], daily_slots(today + timedelta(days=1), cfg))
            self.assertEqual(preview["days"][1]["quiet_window"],
                             daily_quiet_window(today + timedelta(days=1), cfg))
            fixed = self.console.save(original["revision"], {"schedule": {"mode": "fixed"}})
            self.assertEqual(fixed["schedule_preview"]["days"][0]["slots"], sorted(cfg["schedule"]["slots"]))
            self.assertIsNone(fixed["schedule_preview"]["days"][0]["quiet_window"])
            with self.assertRaises(ValueError):
                self.console.save(fixed["revision"], {"schedule": {"random_seed": "d" * 64}})

    def test_legacy_fixed_settings_can_enable_random_without_client_seed(self):
        cfg = load(self.path)
        cfg["schedule"].pop("mode", None)
        cfg["schedule"].pop("random_seed", None)
        self.path.write_text(json.dumps(cfg, ensure_ascii=False))
        enabled = self.console.save(self.console.overview()["revision"], {"schedule": {"mode": "random_daily"}})
        self.assertEqual(enabled["schedule_preview"]["mode"], "random_daily")
        self.assertEqual(len(enabled["config"]["schedule"]["random_seed"]), 64)
        self.assertEqual(len(enabled["schedule_preview"]["days"][0]["slots"]), 10)

    def test_unsupported_fields_cannot_change_model_or_add_key(self):
        for changes in (
            {"ai": {"api_key": "secret"}},
            {"ai": {"model": "other"}},
            {"runtime": {"AUTOPOST_ENABLED": True}},
            {"sources": {}},
        ):
            with self.assertRaises(ValueError):
                self.console.save(self.console.overview()["revision"], changes)
        self.assertEqual(load(self.path)["ai"]["model"], "gpt-6.1-sol")

    def test_invalid_budget_does_not_replace_configuration(self):
        data = self.path.read_bytes()
        with self.assertRaises(ValueError):
            self.console.save(
                self.console.overview()["revision"], {"ai": {"monthly_budget_usd": 50}}
            )
        self.assertEqual(self.path.read_bytes(), data)

    def test_budget_switch_persists_without_resetting_fee_history_or_dormant_amounts(self):
        self.console.save(self.console.overview()["revision"], {
            "ai": {"budget_limits_enabled": True, "daily_budget_usd": 0.08, "monthly_budget_usd": 1.2}
        })
        reports = self.path.parent / "reports"
        reports.mkdir()
        db = Database("sqlite:///" + str(reports / "ai-cost-tests.db"), initialize=True)
        try:
            old = db.reserve_api("openai", "previous", "gpt-6.1-sol", 0.4, NOW)
            db.charge_api(old, 0.4, 321, 45, "charged")
            pending = db.reserve_api("openai", "unknown_previous", "gpt-6.1-sol", 0.02, NOW)
            history = db.rows("SELECT * FROM api_usage ORDER BY id")
            changed = self.console.save(self.console.overview()["revision"], {
                "ai": {"budget_limits_enabled": False}
            })
            saved = load(self.path)
            self.assertFalse(saved["ai"]["budget_limits_enabled"])
            self.assertEqual(saved["ai"]["daily_budget_usd"], 0.08)
            self.assertEqual(saved["ai"]["monthly_budget_usd"], 1.2)
            self.assertIsNone(changed["plan"]["ai_monthly_cap_usd"])
            self.assertEqual(db.rows("SELECT * FROM api_usage ORDER BY id"), history)
            self.assertEqual(db.one("SELECT result FROM api_usage WHERE id=?", (pending,))["result"], "reserved")
            self.assertAlmostEqual(db.api_total("openai", NOW)["cost"], 0.42)
            reenabled = self.console.save(changed["revision"], {"ai": {"budget_limits_enabled": True}})
            self.assertTrue(load(self.path)["ai"]["budget_limits_enabled"])
            self.assertEqual(reenabled["plan"]["ai_monthly_cap_usd"], 1.2)
            self.assertEqual(db.rows("SELECT * FROM api_usage ORDER BY id"), history)
        finally:
            db.close()

    def test_real_publish_actions_have_no_route(self):
        for action in ("live", "run", "resume", "preflight"):
            with self.assertRaises(ValueError):
                self.console.submit(action, {})

    def test_preview_rejects_unbounded_or_publisher_options_before_work(self):
        for options in ({"limit": 0}, {"limit": 6}, {"limit": True}, {"limit": "5"},
                        {"limit": 5, "publish": True}, {"root": "/tmp/other"}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.console.submit("preview", options)
        self.assertFalse(self.console.jobs)

    def test_expired_operator_context_does_not_block_fresh_source_collection(self):
        reports = self.path.parent / "reports"
        reports.mkdir()
        old = {"item": {"published_at": (NOW - timedelta(hours=19)).isoformat()}}
        fresh = {"item": {"published_at": (NOW - timedelta(hours=1)).isoformat()}}
        malformed = {"item": {"published_at": "invalid"}}
        (reports / "console-curated-sources.json").write_text(json.dumps([old, fresh, malformed]))
        with patch("xautoposter.dashboard.now_utc", return_value=NOW):
            self.assertEqual(self.console.curated_sources(), [fresh, malformed])

    def test_preview_job_uses_shared_preview_only_flow_and_sanitizes_output(self):
        from xautoposter.dashboard import public_preview

        result = {"status": "completed", "maximum_preview_posts": 3, "qualified_posts": 1,
                  "preview_posts": [{"topic_id": "fictional-event", "topic": "Fictional topic",
                    "text": "Supported fictional commentary.", "quality_score": 89,
                    "source_ids": ["fixture-source"], "status": "preview_only"}],
                  "news_sources": [{"id": "fixture-source", "source": "fictional-publisher",
                    "title": "Fictional source", "url": "https://example.org/fixture",
                    "published_at": NOW.isoformat()}], "stages": [], "public_posts_created": 0,
                  "finished_at_utc": NOW.isoformat(),
                  "buffer_accessed": False, "production_database_accessed": False,
                  "credentials_read": True, "private_receipt": "must-not-be-exported"}

        def generate(cfg, root, **kwargs):
            self.assertEqual(root, self.path.parent)
            self.assertTrue(kwargs["paid"])
            self.assertEqual(kwargs["max_posts"], 3)
            kwargs["progress"]("正在独立审核…")
            return result

        with (patch("xautoposter.dashboard.run_preview", side_effect=generate) as preview,
              patch("xautoposter.dashboard.save_report") as saved):
            job = self.console.submit("preview", {"limit": 3})
            self.console.executor.shutdown(wait=True)
        actual = self.console.job(job["id"])
        self.assertEqual(actual["state"], "completed")
        self.assertEqual(actual["progress_message"], "正在独立审核…")
        self.assertEqual(actual["result"], public_preview(result))
        self.assertNotIn("private_receipt", actual["result"])
        self.assertFalse(actual["result"]["public_posts_created"])
        preview.assert_called_once()
        saved.assert_called_once_with(self.path.parent, result)

    def test_only_one_job_can_run(self):
        wait = threading.Event()
        started = threading.Event()

        def slow(*args):
            started.set()
            wait.wait(2)
            return {"real_posts": 0}

        with patch("xautoposter.dashboard.simulate", side_effect=slow):
            self.console.submit("simulate", {})
            self.assertTrue(started.wait(1))
            try:
                with self.assertRaises(Conflict):
                    self.console.submit("demo", {})
            finally:
                wait.set()
                self.console.executor.shutdown(wait=True)

    def test_demo_result_has_no_network_or_paid_calls(self):
        with (
            patch("xautoposter.transport.HTTP.request", side_effect=AssertionError("network")),
            patch("xautoposter.dashboard.now_utc", return_value=NOW),
        ):
            job = self.console.submit("demo", {})
            self.console.executor.shutdown(wait=True)
        result = self.console.job(job["id"])
        self.assertEqual(result["state"], "completed")
        self.assertEqual(result["result"]["real_posts"], 0)
        self.assertEqual(result["result"]["billable_calls"], 0)
        self.assertGreater(len(result["result"]["preview"]), 0)
        self.assertLessEqual(len(result["result"]["preview"]), 5)

    def test_job_returns_a_copy(self):
        job = self.console.submit("demo", {})
        job["state"] = "modified"
        self.assertNotEqual(self.console.job(job["id"])["state"], "modified")


class ConsoleHTTPTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "settings.json"
        self.path.write_text(json.dumps(load()))
        self.server = ConsoleServer(0, self.path)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.host = "127.0.0.1:" + str(self.server.server_port)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.temp.cleanup()

    def request(self, method, path, data=None, headers=None):
        h = {"Host": self.host, **(headers or {})}
        body = None if data is None else json.dumps(data)
        if body:
            h.setdefault("Content-Type", "application/json")
        c = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        result = (r.status, r.read(), dict(r.getheaders()))
        c.close()
        return result

    def test_assets_headers_and_no_directory_or_env_read(self):
        for path in ("/", "/app.js", "/style.css"):
            code, _, headers = self.request("GET", path)
            self.assertEqual(code, 200)
            self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
            self.assertEqual(headers["Cache-Control"], "no-store")
        for path in ("/.env", "/../config/settings.json", "/api/live", "/web/"):
            self.assertEqual(self.request("GET", path)[0], 404)

    def test_host_rebinding_and_cross_origin_requests_rejected(self):
        for headers in (
            {"Host": "attacker.example"},
            {"Origin": "https://attacker.example"},
            {"Sec-Fetch-Site": "cross-site"},
        ):
            self.assertEqual(self.request("GET", "/api/overview", headers=headers)[0], 403)

    def test_post_requires_origin_and_csrf(self):
        for headers in (
            {}, {"Origin": self.server.origin}, {"X-Console-Token": self.server.token},
            {"Origin": self.server.origin, "X-Console-Token": "é"},
        ):
            self.assertEqual(self.request("POST", "/api/jobs", {"action": "demo"}, headers)[0], 403)
        headers = {"Origin": self.server.origin, "X-Console-Token": self.server.token}
        self.assertEqual(self.request("POST", "/api/jobs", {"action": "demo"}, headers)[0], 202)

    def test_http_revision_and_validation(self):
        overview = json.loads(self.request("GET", "/api/overview")[1])
        headers = {"Origin": self.server.origin, "X-Console-Token": overview["csrf"]}
        payload = {"revision": overview["revision"], "changes": {"schedule": {"daily_target": 15}}}
        self.assertEqual(self.request("POST", "/api/config", payload, headers)[0], 200)
        self.assertEqual(self.request("POST", "/api/config", payload, headers)[0], 409)

    def test_oversized_json_and_wrong_type_rejected(self):
        headers = {"Origin": self.server.origin, "X-Console-Token": self.server.token}
        self.assertEqual(self.request("POST", "/api/jobs", {"data": "x" * 33000}, headers)[0], 413)
        headers["Content-Type"] = "text/plain"
        self.assertEqual(self.request("POST", "/api/jobs", {"action": "demo"}, headers)[0], 415)

    def test_api_does_not_read_env_or_publish(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": "do-not-return-this-test-key"}):
            with patch("xautoposter.cli.read_env", side_effect=AssertionError("read env")):
                _, body, _ = self.request("GET", "/api/overview")
                self.assertNotIn(b"do-not-return-this-test-key", body)
                self.assertEqual(json.loads(body)["account_connections"], 0)

    def test_doctor_route_is_local_and_does_not_read_env_or_dns(self):
        original = socket.getaddrinfo

        def loopback_only(host, *args, **kwargs):
            # The test HTTP client itself resolves the loopback address.
            if host != "127.0.0.1":
                raise AssertionError("External DNS")
            return original(host, *args, **kwargs)

        with (
            patch("xautoposter.cli.read_env", side_effect=AssertionError("read env")),
            patch("socket.getaddrinfo", side_effect=loopback_only),
        ):
            code, body, _ = self.request("GET", "/api/doctor")
        self.assertEqual(code, 200)
        result = json.loads(body)
        self.assertTrue(result["offline_ready"])
        self.assertFalse(result["accounts_checked"])
        self.assertEqual(result["network_calls"], 0)

    def test_no_inline_script_or_unsafe_html_in_assets(self):
        index = (Path(__file__).parents[1] / "xautoposter/web/index.html").read_text()
        script = (Path(__file__).parents[1] / "xautoposter/web/app.js").read_text()
        self.assertNotIn("onclick=", index)
        self.assertNotIn("innerHTML", script)
        self.assertNotIn("eval(", script)
