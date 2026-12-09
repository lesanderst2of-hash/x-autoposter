"""Regression for oversized feeds and truthful bounded RSS supply reports."""

import importlib.util
import json
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

from xautoposter.collectors import source_failure_reason
from xautoposter.transport import HTTP, RemoteError

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("rss_summary_diagnostic", ROOT / "scripts/source_diagnostic.py")
DIAG = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(DIAG)
DEP = DIAG.dependencies()
PRIVATE_MARKER = "fixture-private-response-must-not-appear"


def readable(counts, seven_day=0):
    return {"status": "read_ok", "sampled_items": sum(counts.values()),
            "eligible_recent_items": counts.get("eligible", 0),
            "current_window_counts": counts, "diagnostic_7_day_eligible_items": seven_day}


class ResponseLimitTests(unittest.TestCase):
    def test_oversize_response_is_closed_and_never_retried_for_get_or_post(self):
        for payload, safe_read in ((None, True), ({"query": "mutation fixture"}, False)):
            with self.subTest(payload=payload):
                http = HTTP(sleep=MagicMock())
                self.assertEqual(http.max_bytes, 2_000_000)
                response = MagicMock()
                response.__enter__.return_value = response
                response.read.return_value = b"x" * (http.max_bytes + 1)
                with patch.object(http.opener, "open", return_value=response) as opened:
                    with self.assertRaises(RemoteError) as caught:
                        http.request("https://example.org/feed/", payload=payload, safe_read=safe_read)
                self.assertEqual(caught.exception.kind, "response_size_limit")
                self.assertEqual(caught.exception.status, 0)
                response.read.assert_called_once_with(http.max_bytes + 1)
                response.__exit__.assert_called_once()
                opened.assert_called_once()
                http.sleep.assert_not_called()

    def test_response_exactly_at_existing_limit_is_accepted(self):
        http = HTTP()
        response = MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = b"x" * http.max_bytes
        response.headers = {"Content-Type": "application/rss+xml"}
        with patch.object(http.opener, "open", return_value=response):
            body, headers = http.request("https://example.org/feed/", safe_read=True)
        self.assertEqual(len(body), 2_000_000)
        self.assertEqual(headers["Content-Type"], "application/rss+xml")

    def test_size_code_is_shared_without_exporting_remote_error_text(self):
        error = RemoteError(PRIVATE_MARKER, kind="response_size_limit")
        self.assertEqual(source_failure_reason(error), "response_size_limit")
        cfg = DEP.load(ROOT / "config/settings.json")
        cfg["sources"] = cfg["sources"][:1]
        cfg["sources"][0]["enabled"] = True  # Test the transport with a fixture feed.
        http = MagicMock()
        http.request.side_effect = error
        with patch.object(DEP, "validate_url", return_value=None):
            result = DIAG.diagnose(cfg, http, datetime(2026, 10, 11, tzinfo=UTC), dep=DEP)
        self.assertEqual(result["source_checks"][0]["reason"], "response_size_limit")
        self.assertEqual(result["summary"]["outcome"], "no_readable_public_rss")
        self.assertEqual(result["summary"]["unavailable_sources"], 1)
        self.assertNotIn(PRIVATE_MARKER, json.dumps(result))
        self.assertEqual(result["ai_calls"], 0)
        self.assertEqual(result["buffer_calls"], 0)


class SupplySummaryTests(unittest.TestCase):
    def test_partial_failures_and_all_stale_samples_remain_distinct(self):
        rows = [readable({"older_than_window": n}, seven_day=s) for n, s in ((20, 2), (10, 0), (25, 14), (10, 10), (20, 6), (25, 25))]
        rows += [{"status": "unavailable", "reason": "transport_or_response_error"},
                 {"status": "unavailable", "reason": "network_timeout"}]
        result = DIAG.summarize_checks(rows)
        self.assertEqual(result["checked_sources"], 8)
        self.assertEqual(result["readable_sources"], 6)
        self.assertEqual(result["unavailable_sources"], 2)
        self.assertEqual(result["sampled_items"], 110)
        self.assertEqual(result["current_window_counts"], {"older_than_window": 110})
        self.assertEqual(result["eligible_recent_items"], 0)
        self.assertEqual(result["diagnostic_7_day_eligible_items"], 57)
        self.assertEqual(result["outcome"], "no_eligible_recent_items")
        self.assertFalse(result["cross_source_dedup_performed"])
        self.assertFalse(result["ai_approval_performed"])

    def test_mixed_filters_are_counted_without_dedup_or_quality_claim(self):
        result = DIAG.summarize_checks([readable({"eligible": 2, "older_than_window": 3}, 5),
                                       readable({"eligible": 1, "political_or_operator_excluded": 1}, 1)])
        self.assertEqual(result["sampled_items"], 7)
        self.assertEqual(result["eligible_recent_items"], 3)
        self.assertEqual(result["outcome"], "local_candidates_available")
        self.assertEqual(sum(result["current_window_counts"].values()), 7)
        self.assertFalse(result["cross_source_dedup_performed"])
        self.assertFalse(result["ai_approval_performed"])

    def test_empty_readable_feed_is_not_reported_as_transport_failure(self):
        result = DIAG.summarize_checks([readable({})])
        self.assertEqual(result["outcome"], "empty_feed_samples")
        self.assertEqual(result["readable_sources"], 1)
        self.assertEqual(result["unavailable_sources"], 0)

    def test_all_failed_sources_cannot_suggest_age_filtering(self):
        result = DIAG.summarize_checks([{"status": "unavailable"}])
        self.assertEqual(result["outcome"], "no_readable_public_rss")
        self.assertEqual(result["current_window_counts"], {})
        self.assertEqual(result["sampled_items"], 0)

    def test_disabled_and_authenticated_sources_have_honest_zero_summary(self):
        self.assertEqual(DIAG.summarize_checks([])["outcome"], "no_enabled_sources")
        result = DIAG.summarize_checks([{"status": "skipped_authenticated_or_non_rss_source"}])
        self.assertEqual(result["skipped_sources"], 1)
        self.assertEqual(result["readable_sources"], 0)
        self.assertEqual(result["unavailable_sources"], 0)
        self.assertEqual(result["outcome"], "no_readable_public_rss")


class FeedScopeDiagnosticTests(unittest.TestCase):
    def test_configured_cloudflare_scope_distinguishes_migrated_global_and_custom(self):
        from xautoposter.source_migrations import CLOUDFLARE_RSS, OLD_CLOUDFLARE_RSS
        cfg = DEP.load(ROOT / 'config/settings.json')
        catalog = json.loads((ROOT / 'config/sources.expansion.json').read_text())
        source = next(s for s in catalog['sources'] if s['id']=='cloudflare-changelog')
        cfg['sources'] = [source]
        for url, expected in ((OLD_CLOUDFLARE_RSS, 'global'), (CLOUDFLARE_RSS, 'workers_ai_product'), ('https://developers.cloudflare.com/changelog/rss/ai-gateway.xml','custom')):
            with self.subTest(scope=expected):
                source['url'] = url
                http = MagicMock()
                http.request.return_value = b'<rss><channel/></rss>', {}
                with patch.object(DEP, 'validate_url', return_value=None):
                    result = DIAG.diagnose(cfg, http, datetime(2026,10,11,tzinfo=UTC), dep=DEP)
                self.assertEqual(result['source_checks'][0]['configured_feed_scope'], expected)
                self.assertEqual(result['project_version'], '1.6.3')
                self.assertEqual(result['diagnostic_version'], '1.3.0')
                self.assertFalse(result['credentials_read'])
                self.assertNotIn(url,json.dumps(result))

    def test_other_feed_does_not_receive_a_guessed_cloudflare_scope(self):
        cfg = DEP.load(ROOT / 'config/settings.json')
        cfg['sources'] = cfg['sources'][:1]
        cfg['sources'][0]['enabled'] = True  # Test scope reporting with a fixture feed.
        http = MagicMock()
        http.request.return_value = b'<rss><channel/></rss>', {}
        with patch.object(DEP, 'validate_url', return_value=None):
            result = DIAG.diagnose(cfg, http, datetime(2026,10,11,tzinfo=UTC), dep=DEP)
        self.assertNotIn('configured_feed_scope',result['source_checks'][0])


if __name__ == "__main__":
    unittest.main()
