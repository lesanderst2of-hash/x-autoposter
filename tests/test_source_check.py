"""Public source diagnostics never borrow AI/Buffer/source credentials."""

import importlib.util
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from test_system import NOW
from xautoposter.config import load

SPEC = importlib.util.spec_from_file_location("source_check_fixture", Path(__file__).resolve().parents[1] / "scripts/check_sources.py")
checker = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(checker)


class SourceCheckTests(unittest.TestCase):
    def test_failure_isolated_empty_feed_is_success_and_no_auth_headers(self):
        cfg = load()
        cfg["sources"] = [
            source for source in cfg["sources"]
            if source.get("enabled") and source["kind"] == "rss" and not source.get("token_env")
        ]
        self.assertGreaterEqual(len(cfg["sources"]), 2)
        failed_url = cfg["sources"][-1]["url"]
        calls = []
        class FakeHTTP:
            def request(self, url, **kwargs):
                calls.append(kwargs)
                if url == failed_url:
                    raise TimeoutError("fixture unavailable")
                return b"<rss><channel/></rss>", {}
        with patch("xautoposter.collectors.validate_url", return_value=None):
            result = checker.check(cfg, FakeHTTP(), NOW)
        self.assertEqual(len(result["source_checks"]), len(cfg["sources"]))
        self.assertEqual(
            [row["source"] for row in result["source_checks"]],
            [source["id"] for source in cfg["sources"]],
        )
        self.assertEqual(
            [row["status"] for row in result["source_checks"]],
            ["read_ok"] * (len(cfg["sources"]) - 1) + ["unavailable"],
        )
        self.assertEqual(len(calls), len(cfg["sources"]))
        self.assertTrue(all(row["eligible_recent_items"] == 0 for row in result["source_checks"]))
        self.assertTrue(all("headers" not in call for call in calls))
        self.assertFalse(result["credentials_read"])
        self.assertEqual(result["ai_calls"], 0)

    def test_authenticated_api_is_skipped_without_reading_environment_token(self):
        cfg = load()
        cfg["sources"] = [{"id": "token-source", "kind": "json", "enabled": True, "token_env": "SOURCE_NEWS_TOKEN"}]
        with patch("xautoposter.collectors.os.environ", side_effect=AssertionError("credentials")):
            result = checker.check(cfg, None, NOW)
        self.assertEqual(result["source_checks"][0]["status"], "skipped_authenticated_or_non_rss_source")
        self.assertNotIn("Authorization", json.dumps(result))
