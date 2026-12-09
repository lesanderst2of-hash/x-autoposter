"""Offline safety/diagnostic regressions; no live network, AI or publishing."""

import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from xml.sax.saxutils import escape

PROJECT = Path(__file__).resolve().parents[1]
ROOT = PROJECT / "scripts"
sys.path.insert(0, str(PROJECT))
SPEC = importlib.util.spec_from_file_location("rss_diagnostic_fixture", ROOT / "source_diagnostic.py")
diag = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(diag)
DEP = diag.dependencies()
NOW = datetime(2026, 10, 11, 7, 34, 55, tzinfo=UTC)
UNISSUED_MARKER = "fixture-never-issued-private-marker-4829"
SUMMARY = "A fictional software update improves export speed with documented options for ordinary users."


def item(hours=1, *, title="Fictional software update", summary=SUMMARY, url="https://www.apple.com.cn/newsroom/fixture/", date=None):
    timestamp = (NOW - timedelta(hours=hours)).isoformat() if date is None else date
    return {"title": title, "url": url, "summary": summary, "published_at": timestamp}


def feed(items):
    return ("<rss><channel>" + "".join("<item><title>" + escape(i["title"]) + "</title><link>" + escape(i["url"]) + "</link><description>" + escape(i["summary"]) + "</description><pubDate>" + escape(i["published_at"]) + "</pubDate></item>" for i in items) + "</channel></rss>").encode()


class FakeHTTP:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def request(self, url, **kwargs):
        self.calls.append((url, kwargs))
        value = self.responses[url]
        if isinstance(value, Exception):
            raise value
        return value, {"Content-Type": "application/rss+xml; charset=utf-8"}


class DiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.cfg = DEP.load(PROJECT / "config/settings.json")
        self.cfg["sources"] = self.cfg["sources"][:1]
        self.src = self.cfg["sources"][0]
        self.src["enabled"] = True  # Fixture transport is independent of account coverage.

    def inspect(self, body, cfg=None):
        cfg = cfg or self.cfg
        http = FakeHTTP({s["url"]: body for s in cfg["sources"]})
        with patch.object(DEP, "validate_url", return_value=None):
            result = diag.diagnose(cfg, http, NOW, dep=DEP)
        self.assertEqual(result["ai_calls"], 0)
        self.assertEqual(result["buffer_calls"], 0)
        self.assertFalse(result["credentials_read"])
        self.assertFalse(result["configuration_changed"])
        self.assertEqual(result["public_posts_created"], 0)
        self.assertTrue(all(kwargs == {"safe_read": True, "attempts": 2} for _, kwargs in http.calls))
        return result["source_checks"][0]

    def test_empty_real_rss_is_read_ok(self):
        row = self.inspect(feed([]))
        self.assertEqual(row["status"], "read_ok")
        self.assertEqual(row["sampled_items"], 0)
        self.assertEqual(row["current_window_counts"], {})

    def test_zero_recent_due_to_age_does_not_change_config(self):
        original = json.dumps(self.cfg, sort_keys=True)
        row = self.inspect(feed([item(48)]))
        self.assertEqual(row["eligible_recent_items"], 0)
        self.assertEqual(row["current_window_counts"], {"older_than_window": 1})
        self.assertEqual(row["diagnostic_7_day_eligible_items"], 1)
        self.assertEqual(json.dumps(self.cfg, sort_keys=True), original)

    def test_dates_and_summary_reasons_are_counted_once(self):
        row = self.inspect(feed([item(), item(48), item(-2), item(date="2026-10-11T07:00:00"), item(summary="Too short.")]))
        self.assertEqual(row["eligible_recent_items"], 1)
        self.assertEqual(row["current_window_counts"], {"eligible": 1, "older_than_window": 1, "future_date": 1, "missing_or_ambiguous_date": 1, "insufficient_summary": 1})
        self.assertEqual(sum(row["current_window_counts"].values()), row["sampled_items"])
        self.assertEqual(sum(row["diagnostic_7_day_counts"].values()), row["sampled_items"])

    def test_early_political_rejection_also_applies_to_wider_window(self):
        row = self.inspect(feed([item(48, summary=SUMMARY + " 中国政治"), item(title="中国政府政策讨论")]))
        self.assertEqual(row["current_window_counts"], {"older_than_window": 1, "political_or_operator_excluded": 1})
        self.assertEqual(row["diagnostic_7_day_counts"], {"political_or_operator_excluded": 2})
        self.assertEqual(row["diagnostic_7_day_eligible_items"], 0)

    def test_whole_summary_is_checked_before_truncation(self):
        row = self.inspect(feed([item(summary=SUMMARY * 100 + " 中国政治")]))
        self.assertEqual(row["current_window_counts"], {"political_or_operator_excluded": 1})

    def test_article_allowlist_is_retained(self):
        row = self.inspect(feed([item(url="https://wrong.example.invalid/fixture/"), item(url="https://127.0.0.1/"), item(url="https://www.apple.com.cn/path/?token=fixture")]))
        self.assertEqual(row["current_window_counts"], {"article_url_or_item_invalid": 3})
        self.assertEqual(row["eligible_recent_items"], 0)

    def test_html_error_does_not_expose_page_content(self):
        row = self.inspect(("<!DOCTYPE html><html><body>" + UNISSUED_MARKER + "</body></html>").encode())
        self.assertEqual(row["reason"], "html_instead_of_rss")
        self.assertTrue(row["doctype_present"])
        self.assertNotIn(UNISSUED_MARKER, json.dumps(row))

    def test_rss_dtd_and_entities_are_not_relaxed(self):
        row = self.inspect(b'<!DOCTYPE rss [<!ENTITY x SYSTEM "file:///etc/passwd">]><rss><channel/></rss>')
        self.assertEqual(row["reason"], "xml_declarations_blocked")
        self.assertTrue(row["entity_declaration_present"])
        self.assertEqual(row["status"], "unavailable")
        self.assertTrue(row["actual_xml_declaration_blocked"])

    def test_declaration_marker_in_cdata_is_identified_without_rejecting_feed(self):
        body = b'<rss><channel><item><description><![CDATA[<!DOCTYPE html><p>fixture</p>]]></description></item></channel></rss>'
        row = self.inspect(body)
        self.assertEqual(row["status"], "read_ok")
        self.assertTrue(row["doctype_present"])
        self.assertFalse(row["actual_xml_declaration_blocked"])
        self.assertEqual(row["declaration_marker_scope"], "literal_text_or_comment")

    def test_normal_window_boundary_is_retained_with_safe_xml(self):
        row = self.inspect(feed([item(18), item(18 + 1 / 3600)]))
        self.assertEqual(row["eligible_recent_items"], 1)
        self.assertEqual(row["current_window_counts"], {"eligible": 1, "older_than_window": 1})

    def test_invalid_xml_and_unsupported_encoding(self):
        self.assertEqual(self.inspect(b"<rss>")["reason"], "invalid_xml")
        self.assertEqual(self.inspect(b"\xff\xfe<rss>")["reason"], "unsupported_feed_encoding")

    def test_other_xml_is_not_falsely_reported_as_rss(self):
        row = self.inspect(b"<urlset><url/></urlset>")
        self.assertEqual(row["reason"], "unexpected_xml_document")
        self.assertEqual(row["status"], "unavailable")

    def test_sample_limit_is_exposed_not_claimed_as_total_feed_count(self):
        self.cfg["collection"]["max_items_per_source"] = 2
        row = self.inspect(feed([item(), item(), item()]))
        self.assertEqual(row["sample_limit"], 2)
        self.assertEqual(row["sampled_items"], 2)
        self.assertNotIn("total_feed_entries", row)

    def test_redirect_rate_limit_and_tls_errors_have_fixed_codes(self):
        for error, code in ((DEP.RemoteError(UNISSUED_MARKER, 301), "redirect_not_followed"), (DEP.RemoteError(UNISSUED_MARKER, 429), "rate_limited"), (DEP.RemoteError(UNISSUED_MARKER, kind="tls_certificate"), "tls_certificate")):
            with self.subTest(code=code):
                row = self.inspect(error)
                self.assertEqual(row["reason"], code)
                self.assertNotIn(UNISSUED_MARKER, json.dumps(row))
                if error.status:
                    self.assertEqual(row["http_status"], error.status)

    def test_non_public_dns_policy_is_not_bypassed(self):
        with patch.object(DEP, "validate_url", side_effect=DEP.OutboundPolicyError("non_public_dns")):
            http = FakeHTTP({})
            result = diag.diagnose(self.cfg, http, NOW, dep=DEP)
        self.assertEqual(result["source_checks"][0]["reason"], "non_public_dns")
        self.assertEqual(http.calls, [])

    def test_generic_value_error_is_safe_and_distinguishes_phase(self):
        error = ValueError(UNISSUED_MARKER)
        self.assertEqual(self.inspect(error)["reason"], "transport_policy_rejected")
        with patch.object(DEP, "validate_url", side_effect=error):
            result = diag.diagnose(self.cfg, FakeHTTP({}), NOW, dep=DEP)
        self.assertEqual(result["source_checks"][0]["reason"], "source_address_rejected")
        self.assertNotIn(UNISSUED_MARKER, json.dumps(result))

    def test_one_failed_source_does_not_discard_other_results(self):
        cfg = DEP.load(PROJECT / "config/settings.json")
        cfg["sources"] = [
            source for source in cfg["sources"]
            if source.get("enabled") and source["kind"] == "rss" and not source.get("token_env")
        ]
        self.assertGreaterEqual(len(cfg["sources"]), 2)
        http = FakeHTTP({src["url"]: feed([]) for src in cfg["sources"]})
        http.responses[cfg["sources"][-1]["url"]] = ValueError(UNISSUED_MARKER)
        progress = []
        with patch.object(DEP, "validate_url", return_value=None):
            result = diag.diagnose(cfg, http, NOW, dep=DEP, progress=progress.append)
        self.assertEqual(len(progress), len(cfg["sources"]))
        self.assertEqual(
            [row["source"] for row in result["source_checks"]],
            [source["id"] for source in cfg["sources"]],
        )
        self.assertEqual(
            [row["status"] for row in result["source_checks"]],
            ["read_ok"] * (len(cfg["sources"]) - 1) + ["unavailable"],
        )
        self.assertNotIn(UNISSUED_MARKER, json.dumps(result))

    def test_authenticated_and_non_rss_sources_never_fetch_or_read_credentials(self):
        self.cfg["sources"] = [dict(self.src, token_env="SOURCE_FIXTURE_TOKEN"), dict(self.src, id="json-fixture", kind="json")]
        with patch("xautoposter.collectors.os.environ", side_effect=AssertionError("must not read credentials")):
            result = diag.diagnose(self.cfg, None, NOW, dep=DEP)
        self.assertEqual([row["status"] for row in result["source_checks"]], ["skipped_authenticated_or_non_rss_source"] * 2)
        self.assertFalse(result["credentials_read"])

    def test_report_excludes_titles_summaries_urls_and_error_text(self):
        row = self.inspect(feed([item(title=UNISSUED_MARKER, summary=SUMMARY + UNISSUED_MARKER)]))
        text = json.dumps(row)
        self.assertNotIn(UNISSUED_MARKER, text)
        self.assertNotIn("https://", text)
        self.assertNotIn(SUMMARY, text)

    def test_cli_exit_code_counts_only_checked_rss_and_requires_one(self):
        fields = {name: name for name in ("title", "url", "summary", "published_at")}
        public_json = {**self.src, "id": "public-json", "kind": "json", "fields": fields}
        authenticated = {**public_json, "id": "authenticated-json", "token_env": "SOURCE_FIXTURE_TOKEN"}
        cases = (
            ([self.src, public_json, authenticated], feed([]), 0, 1, 0, 2),
            ([public_json, authenticated], feed([]), 2, 0, 0, 2),
            ([self.src, public_json], TimeoutError("fixture unavailable"), 2, 0, 1, 1),
        )
        for sources, response, expected_exit, readable, unavailable, skipped in cases:
            with self.subTest(expected_exit=expected_exit, sources=len(sources)), tempfile.TemporaryDirectory() as tmp:
                target = Path(tmp)
                (target / "config").mkdir()
                (target / "xautoposter").mkdir()
                cfg = {**self.cfg, "sources": sources}
                (target / "config/settings.json").write_text(json.dumps(cfg), encoding="utf-8")
                for name in ("collectors.py", "transport.py"):
                    (target / "xautoposter" / name).write_text("# project marker\n", encoding="utf-8")
                http = FakeHTTP({self.src["url"]: response})
                with (patch.object(diag, "dependencies", return_value=DEP),
                      patch.object(diag.sys, "path", list(sys.path)),
                      patch.object(DEP, "HTTP", return_value=http),
                      patch.object(DEP, "now_utc", return_value=NOW),
                      patch.object(DEP, "validate_url", return_value=None),
                      redirect_stdout(io.StringIO())):
                    self.assertEqual(diag.main(["--project", str(target)]), expected_exit)
                report = json.loads((target / "reports/source-diagnostic.json").read_text())
                self.assertEqual(report["summary"]["readable_sources"], readable)
                self.assertEqual(report["summary"]["unavailable_sources"], unavailable)
                self.assertEqual(report["summary"]["skipped_sources"], skipped)
                self.assertEqual(len(http.calls), readable + unavailable)
                self.assertFalse(report["credentials_read"])
                self.assertEqual((report["ai_calls"], report["buffer_calls"]), (0, 0))

    def test_offline_cli_creates_only_new_report_and_preserves_config_and_credentials(self):
        cfg = DEP.load(PROJECT / "config/settings.json")
        cfg["sources"] = []
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)
            (target / "config").mkdir()
            (target / "xautoposter").mkdir()
            (target / "reports").mkdir()
            original_config = json.dumps(cfg).encode()
            (target / "config/settings.json").write_bytes(original_config)
            (target / "xautoposter/collectors.py").write_text("# project marker\n")
            (target / "xautoposter/transport.py").write_text("# project marker\n")
            (target / ".env").write_text(UNISSUED_MARKER)
            (target / "reports/source-check.json").write_text("previous report")
            opened = []
            original_open = Path.open
            def guarded_open(path, *args, **kwargs):
                opened.append(str(path))
                if path.name == ".env":
                    raise AssertionError("credential file opened")
                return original_open(path, *args, **kwargs)
            with patch.object(diag, "dependencies", return_value=DEP), patch.object(diag.sys, "path", list(sys.path)), patch.object(Path, "open", guarded_open):
                self.assertEqual(diag.main(["--project", str(target)]), 2)
            self.assertFalse(any(Path(path).name == ".env" for path in opened))
            self.assertEqual((target / ".env").read_text(), UNISSUED_MARKER)
            self.assertEqual((target / "config/settings.json").read_bytes(), original_config)
            self.assertEqual((target / "reports/source-check.json").read_text(), "previous report")
            report = json.loads((target / "reports/source-diagnostic.json").read_text())
            self.assertEqual(report["ai_calls"], 0)
            self.assertEqual(report["source_checks"], [])

    def test_missing_project_does_not_create_report_or_connect(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(diag, "dependencies", side_effect=AssertionError("unexpected imports")):
            self.assertEqual(diag.main(["--project", tmp]), 2)
            self.assertFalse((Path(tmp) / "reports").exists())

    def test_cli_help_requires_no_project_or_credentials(self):
        result = subprocess.run([sys.executable, str(ROOT / "source_diagnostic.py"), "--help"], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0)
        self.assertIn("--project", result.stdout)


if __name__ == "__main__":
    unittest.main()
