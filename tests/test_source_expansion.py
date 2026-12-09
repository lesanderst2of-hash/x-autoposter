"""Source-supply diagnostics and offline expansion; no provider credentials/calls."""

import copy
import importlib.util
import json
import os
import socket
import tempfile
import unittest
from collections import Counter
from dataclasses import asdict
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import test_news_preview as FIX
import test_buffer_connection as CONNECT
from xautoposter.collectors import Collector, source_failure_reason, XMLPolicyError
from xautoposter.config import load
from xautoposter.news_preview import collection_summary, run_preview, usable_news
from xautoposter.security import atomic_write, local_file_lock
from xautoposter.source_expansion import expand
from xautoposter.transport import RemoteError, LocalProxyError

ROOT = Path(__file__).resolve().parents[1]
CATALOG = ROOT / "config/sources.expansion.json"
SPEC = importlib.util.spec_from_file_location(
    "source_expand_cli_fixture", ROOT / "scripts/expand_sources.py"
)
CLI = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CLI)


def raw_item(**changes):
    return {
        "url": "https://github.blog/changelog/export",
        "title": "GitHub adds export",
        "summary": FIX.SUMMARY,
        "published_at": FIX.NOW.isoformat(),
        **changes,
    }


class CollectionDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.cfg = load()
        self.src = next(s for s in self.cfg["sources"] if s["id"] == "github-changelog")
        self.src["enabled"] = True  # Synthetic collection does not follow account source toggles.
        self.cfg["sources"] = [self.src]
        self.collector = Collector(None, self.cfg)
        self.collector.register("rss", lambda src: [])
        self.dns = patch("xautoposter.security.public_addresses", return_value=[])
        self.dns.start()

    def tearDown(self):
        self.dns.stop()

    def test_every_local_filter_is_counted_without_retaining_source_text(self):
        items = [
            raw_item(),
            raw_item(published_at=(FIX.NOW - timedelta(hours=19)).isoformat()),
            raw_item(published_at="2026-10-11"),
            raw_item(published_at=(FIX.NOW + timedelta(hours=1)).isoformat()),
            raw_item(title="China politics announcement"),
            raw_item(title=""),
            raw_item(summary="Tiny"),
            raw_item(summary=FIX.KEY),
            raw_item(url="https://private.invalid/secret"),
            None,
        ]
        self.collector.register("rss", lambda src: items)
        result = self.collector.collect(FIX.NOW)
        self.assertEqual(len(result), 1)
        row = self.collector.diagnostics[0]
        self.assertEqual(row["sampled_items"], 10)
        self.assertEqual(row["eligible_recent_items"], 1)
        self.assertEqual(
            row["filter_counts"],
            {
                "eligible": 1,
                "older_than_window": 1,
                "missing_or_ambiguous_date": 1,
                "future_date": 1,
                "political_or_operator_excluded": 1,
                "missing_title": 1,
                "insufficient_summary": 1,
                "credential_like_text": 1,
                "article_url_or_item_invalid": 2,
            },
        )
        self.assertNotIn(FIX.KEY, json.dumps(row))
        self.assertNotIn("private.invalid", json.dumps(row))
        self.assertEqual(sum(row["filter_counts"].values()), row["sampled_items"])

    def test_boundary_dates_keep_exact_original_age_and_future_limits(self):
        for age, reason in [
            (timedelta(hours=18), "eligible"),
            (timedelta(hours=18, microseconds=1), "older_than_window"),
            (-timedelta(minutes=5), "eligible"),
            (-timedelta(minutes=5, microseconds=1), "future_date"),
        ]:
            _, actual = self.collector.convert_with_reason(
                self.src, raw_item(published_at=(FIX.NOW - age).isoformat()), FIX.NOW
            )
            self.assertEqual(actual, reason)

    def test_disabled_sources_are_never_fetched_and_stats_reset(self):
        self.collector.register("rss", lambda src: [raw_item()])
        self.assertEqual(len(self.collector.collect(FIX.NOW)), 1)
        self.src["enabled"] = False
        self.assertEqual(self.collector.collect(FIX.NOW), [])
        self.assertEqual(self.collector.diagnostics, [])
        self.assertEqual(self.collector.errors, [])

    def test_empty_feed_is_distinct_from_unavailable_and_counts_obey_sample_cap(self):
        self.collector.collect(FIX.NOW)
        self.assertEqual(self.collector.diagnostics[0]["status"], "read_ok")
        self.assertEqual(self.collector.diagnostics[0]["sampled_items"], 0)
        self.cfg["collection"]["max_items_per_source"] = 2
        self.collector.register("rss", lambda src: [raw_item()] * 10)
        self.collector.collect(FIX.NOW)
        self.assertEqual(self.collector.diagnostics[0]["sampled_items"], 2)
        self.collector.register("rss", lambda src: (_ for _ in ()).throw(socket.gaierror(FIX.KEY)))
        self.collector.collect(FIX.NOW)
        self.assertEqual(self.collector.diagnostics[0]["reason"], "dns_failed")
        self.assertNotIn(FIX.KEY, json.dumps(self.collector.diagnostics))

    def test_failure_reason_never_uses_remote_text_or_unknown_code(self):
        for error, expected in [
            (RemoteError(FIX.KEY, 301), "redirect_not_followed"),
            (RemoteError(FIX.KEY, 429), "rate_limited"),
            (RemoteError(FIX.KEY, 503), "http_or_transport_error"),
            (RemoteError(FIX.KEY, kind=FIX.KEY), "http_or_transport_error"),
            (XMLPolicyError(FIX.KEY), "xml_policy_rejected"),
            (LocalProxyError(FIX.KEY), "source_or_item_format_error"),
        ]:
            self.assertEqual(source_failure_reason(error), expected)

    def test_preview_all_sources_failed_vs_no_enabled_sources_cost_zero(self):
        with tempfile.TemporaryDirectory() as temp:
            result = run_preview(
                self.cfg, Path(temp), source_http=FIX.PublicRSS(b"<html/>"), clock=lambda: FIX.NOW
            )
            self.assertEqual(result["collection_outcome"], "all_sources_unavailable")
            self.assertEqual(result["status"], "no_recent_news")
            self.assertEqual(result["source_diagnostics"][0]["reason"], "html_instead_of_rss")
            self.assertFalse(result["credentials_read"])
            self.assertEqual(result["billable_requests_attempted"], 0)
            self.src["enabled"] = False
            result = run_preview(self.cfg, Path(temp), clock=lambda: FIX.NOW)
            self.assertEqual(result["collection_outcome"], "no_enabled_public_sources")
            self.assertEqual(result["source_diagnostics"], [])

    def test_old_news_preview_has_explanation_and_no_key_access(self):
        with tempfile.TemporaryDirectory() as temp:
            result = run_preview(
                self.cfg,
                Path(temp),
                source_http=FIX.PublicRSS(FIX.feed(now=FIX.NOW - timedelta(hours=19))),
                clock=lambda: FIX.NOW,
            )
            self.assertEqual(result["collection_outcome"], "no_eligible_items")
            self.assertEqual(
                result["source_diagnostics"][0]["filter_counts"], {"older_than_window": 1}
            )
            self.assertIn("超过时效1", collection_summary(result))
            self.assertFalse(result["credentials_read"])

    def test_post_collection_duplicate_trust_and_candidate_limit_counted(self):
        base = asdict(self.collector.convert(self.src, raw_item(), FIX.NOW))
        items = [
            base,
            copy.deepcopy(base),
            {**base, "id": "low-trust", "title_hash": "low", "trust": 0.1},
            {**base, "id": "new-1", "title_hash": "new-1"},
            {**base, "id": "new-2", "title_hash": "new-2"},
        ]
        self.cfg["collection"]["max_candidates"] = 1
        counts = Counter()
        result = usable_news(items, self.cfg, FIX.NOW, counts=counts)
        self.assertEqual(len(result), 1)
        self.assertEqual(
            counts, Counter(duplicate_url_or_title=1, below_minimum_trust=1, candidate_limit=2)
        )

    def test_partial_failure_keeps_other_source_and_ordered_stats(self):
        other = {**self.src, "id": "other-fixture"}
        self.cfg["sources"].append(other)
        self.collector.register(
            "rss",
            lambda src: (
                [raw_item()]
                if src["id"] == "other-fixture"
                else (_ for _ in ()).throw(RemoteError(FIX.KEY, 503))
            ),
        )
        self.assertEqual(len(self.collector.collect(FIX.NOW)), 1)
        self.assertEqual(
            [r["status"] for r in self.collector.diagnostics], ["unavailable", "read_ok"]
        )


class SourceExpansionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "旧 项目 中文"
        self.root.mkdir()
        self.cfg = load()
        self.catalog_sources = json.loads(CATALOG.read_text(encoding="utf-8"))["sources"]
        catalog_ids = {source["id"] for source in self.catalog_sources}
        # Exercise first-time expansion even when the operator already expanded
        # the installed configuration; runtime source choices are not fixtures.
        self.cfg["sources"] = [
            source for source in self.cfg["sources"] if source["id"] not in catalog_ids
        ]
        atomic_write(self.root / "config/settings.json", json.dumps(self.cfg, ensure_ascii=False))
        atomic_write(
            self.root / "config/sources.expansion.json", CATALOG.read_text(encoding="utf-8")
        )
        self.protected = {
            ".env": b"unissued-secret-must-not-read",
            "reports/ai-cost-tests.db": b"prior-cost",
            "reports/buffer-live-test.db": b"prior-sent",
            ".venv/keep": b"keep-environment",
        }
        for name, data in self.protected.items():
            p = self.root / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
        self.dns = patch(
            "socket.getaddrinfo", side_effect=AssertionError("offline expansion must not use DNS")
        )
        self.dns.start()

    def tearDown(self):
        self.dns.stop()
        self.temp.cleanup()

    def write_config(self):
        atomic_write(self.root / "config/settings.json", json.dumps(self.cfg, ensure_ascii=False))

    def test_expansion_preserves_preferences_budgets_secret_ledgers_and_backup(self):
        self.cfg["sources"][0]["enabled"] = False
        self.cfg["editorial"]["blocked_terms"] = ["自定义"]
        self.cfg["ai"]["monthly_budget_usd"] = 1.0
        self.cfg["schedule"]["daily_target"] = 12
        self.write_config()
        before = (self.root / "config/settings.json").read_bytes()
        original_read = Path.read_text

        def read(path, *args, **kwargs):
            if path.name == ".env" or path.suffix == ".db":
                raise AssertionError("private state opened")
            return original_read(path, *args, **kwargs)

        with patch.object(Path, "read_text", read):
            result = expand(self.root)
        current = load(self.root / "config/settings.json")
        baseline_count = len(self.cfg["sources"])
        self.assertEqual(len(current["sources"]), baseline_count + len(self.catalog_sources))
        self.assertEqual(current["sources"][:baseline_count], self.cfg["sources"])
        self.assertEqual(current["sources"][baseline_count:], self.catalog_sources)
        self.assertEqual(
            {k: v for k, v in current.items() if k != "sources"},
            {k: v for k, v in self.cfg.items() if k != "sources"},
        )
        self.assertEqual((self.root / "config/before-source-expansion.json").read_bytes(), before)
        self.assertEqual(result["ai_calls"], 0)
        self.assertFalse(result["credentials_read"])
        for name, data in self.protected.items():
            self.assertEqual((self.root / name).read_bytes(), data)
        if os.name != "nt":
            self.assertEqual((self.root / "config/settings.json").stat().st_mode & 0o777, 0o600)

    def test_rerun_is_noop_and_never_reenables_or_rewrites_existing_catalog_id(self):
        expand(self.root)
        self.cfg = load(self.root / "config/settings.json")
        source = next(s for s in self.cfg["sources"] if s["id"] == "cloudflare-blog")
        source.update(enabled=False, url="https://blog.cloudflare.com/custom-rss/", trust=0.8)
        self.write_config()
        before = (self.root / "config/settings.json").read_bytes()
        backup = (self.root / "config/before-source-expansion.json").read_bytes()
        result = expand(self.root)
        self.assertEqual(result["status"], "already_present")
        self.assertEqual((self.root / "config/settings.json").read_bytes(), before)
        self.assertEqual((self.root / "config/before-source-expansion.json").read_bytes(), backup)

    def test_check_only_does_not_change_config_or_write_backup(self):
        before = (self.root / "config/settings.json").read_bytes()
        result = expand(self.root, check_only=True)
        self.assertEqual(result["status"], "checked")
        self.assertFalse(result["configuration_changed"])
        self.assertEqual((self.root / "config/settings.json").read_bytes(), before)
        self.assertFalse((self.root / "config/before-source-expansion.json").exists())

    def test_source_cap_blocks_before_any_write(self):
        src = self.cfg["sources"][0]
        self.cfg["sources"] += [
            {**src, "id": "extra-" + str(i), "enabled": False}
            for i in range(20 - len(self.cfg["sources"]))
        ]
        self.write_config()
        before = (self.root / "config/settings.json").read_bytes()
        with self.assertRaises(ValueError):
            expand(self.root)
        self.assertEqual((self.root / "config/settings.json").read_bytes(), before)
        self.assertFalse((self.root / "config/before-source-expansion.json").exists())

    def test_bad_or_authenticated_or_duplicate_catalog_rejected(self):
        good = json.loads(CATALOG.read_text(encoding="utf-8"))
        variants = [
            {**good, "catalog_version": True},
            {**good, "sources": good["sources"] + [good["sources"][0]]},
        ]
        for key, value in [
            ("kind", "json"),
            ("token_env", "SOURCE_FAKE"),
            ("url", "https://127.0.0.1/feed"),
            ("enabled", False),
        ]:
            bad = copy.deepcopy(good)
            bad["sources"][0][key] = value
            variants.append(bad)
        before = (self.root / "config/settings.json").read_bytes()
        for bad in variants:
            atomic_write(self.root / "config/sources.expansion.json", json.dumps(bad))
            with self.assertRaises(ValueError):
                expand(self.root)
            self.assertEqual((self.root / "config/settings.json").read_bytes(), before)

    def test_symlink_catalog_and_reports_rejected_before_config_write(self):
        catalog = self.root / "config/sources.expansion.json"
        original = catalog.read_bytes()
        catalog.unlink()
        catalog.symlink_to(CATALOG)
        with self.assertRaises(ValueError):
            expand(self.root)
        catalog.unlink()
        catalog.write_bytes(original)
        reports = self.root / "reports"
        for p in reports.iterdir():
            p.unlink()
        reports.rmdir()
        reports.symlink_to(self.root / ".venv")
        before = (self.root / "config/settings.json").read_bytes()
        with self.assertRaises(ValueError):
            expand(self.root)
        self.assertEqual((self.root / "config/settings.json").read_bytes(), before)

    def test_config_lock_blocks_without_writes(self):
        before = (self.root / "config/settings.json").read_bytes()
        with local_file_lock(str(self.root / "config/settings.json") + ".console.lock") as acquired:
            self.assertTrue(acquired)
            with self.assertRaises(ValueError):
                expand(self.root)
        self.assertEqual((self.root / "config/settings.json").read_bytes(), before)

    def test_atomic_config_failure_keeps_original_and_private_backup(self):
        before = (self.root / "config/settings.json").read_bytes()

        def write(path, data):
            if path.name == "settings.json":
                raise OSError("fixture disk failure")
            return atomic_write(path, data)

        with patch("xautoposter.source_expansion.atomic_write", side_effect=write):
            with self.assertRaises(OSError):
                expand(self.root)
        self.assertEqual((self.root / "config/settings.json").read_bytes(), before)
        self.assertEqual((self.root / "config/before-source-expansion.json").read_bytes(), before)

    def test_cli_check_and_real_apply_write_only_safe_report(self):
        self.assertEqual(CLI.main(["--project", str(self.root), "--check"]), 0)
        self.assertFalse((self.root / "reports/source-expansion.json").exists())
        self.assertEqual(CLI.main(["--project", str(self.root)]), 0)
        report = json.loads((self.root / "reports/source-expansion.json").read_text())
        self.assertEqual(report["added_sources"], [s["id"] for s in self.catalog_sources])
        self.assertNotIn("unissued-secret", json.dumps(report))
        self.assertFalse(report["automation_enabled_by_this_operation"])
        if os.name != "nt":
            self.assertEqual(
                (self.root / "reports/source-expansion.json").stat().st_mode & 0o777, 0o600
            )

    def test_same_publisher_cloudflare_feeds_not_independent_confirmations(self):
        expand(self.root)
        sources = load(self.root / "config/settings.json")["sources"]
        self.assertEqual(
            {s["publisher"] for s in sources if s["id"].startswith("cloudflare-")}, {"Cloudflare"}
        )


class SourceExpansionLauncherTests(CONNECT.BufferLauncherTests):
    def test_commands_update_first_then_use_original_project_and_bounded_flags(self):
        result, calls, target, incoming = self.run_launcher("expand-sources.command")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(calls), 4)
        self.assertEqual(calls[0]["argv"], ["-u", incoming + "/scripts/update_local.py", "--resolve-target"])
        self.assertEqual(calls[1]["argv"], ["-u", incoming + "/scripts/update_local.py", "--target", target])
        self.assertEqual(
            calls[2]["argv"], ["-u", target + "/scripts/expand_sources.py", "--project", target]
        )
        self.assertEqual(
            calls[3]["argv"], ["-u", target + "/scripts/source_diagnostic.py", "--project", target]
        )
        self.assertTrue(all(c["pythonpath"] is None and c["pythonhome"] is None for c in calls))
        self.assertFalse(any("--paid" in c["argv"] or "--publish-one" in c["argv"] for c in calls))

    def test_failed_offline_update_blocks_connection_or_post_command(self):
        result, calls, _, _ = self.run_launcher("expand-sources.command", update_exit=2)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
