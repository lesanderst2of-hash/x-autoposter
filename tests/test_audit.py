"""Audit regressions: SQL parsing, deployment scripts, malformed feeds and portability."""

import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_system import Base, NOW, StubHTTP
from xautoposter.ai import BudgetExceeded
from xautoposter.buffer import Buffer
from xautoposter.collectors import Collector
from xautoposter.config import load, validate
from xautoposter.database import Database
from xautoposter.demo import news_fixtures

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(
    importlib.util.find_spec("pglast"), "Install requirements-dev for PostgreSQL parser checks"
)
class PostgreSQLParsingTests(unittest.TestCase):
    def test_initialization_uses_valid_postgresql_with_semicolons_in_comments(self):
        from pglast import parse_sql

        calls = []

        class ParsingConnection:
            def execute(self, sql, params=(), **kwargs):
                self.assert_no_params = not params
                parse_sql(sql)
                calls.append(sql)
                return self

            def fetchone(self):
                return {"v": 2}

        db = Database.__new__(Database)
        db.pg, db.conn = True, ParsingConnection()
        db.initialize()
        self.assertEqual(calls[0], "BEGIN")
        self.assertIn("COMMIT", calls)
        self.assertTrue(any("original history and pause flag" in sql for sql in calls))

    def test_supabase_sql_parses_with_postgresql_parser(self):
        from pglast import parse_sql

        self.assertGreater(
            len(parse_sql((ROOT / "sql/supabase.sql").read_text(encoding="utf-8"))), 20
        )

    def test_initialization_failure_rolls_back(self):
        calls = []

        class BrokenConnection:
            def execute(self, sql, params=(), **kwargs):
                calls.append(sql)
                if "CREATE TABLE" in sql:
                    raise RuntimeError("synthetic DDL failure")

        db = Database.__new__(Database)
        db.pg, db.conn = True, BrokenConnection()
        with self.assertRaises(RuntimeError):
            db.initialize()
        self.assertEqual(calls[-1], "ROLLBACK")
        self.assertNotIn("COMMIT", calls)


class DeploymentTests(unittest.TestCase):
    def test_schedule_helper_works_without_installed_package_or_pythonpath(self):
        original_editorial = load(ROOT / "config/settings.json")["editorial"]
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp)
            for directory in ("scripts", "config", ".github", "xautoposter"):
                shutil.copytree(
                    ROOT / directory,
                    destination / directory,
                    ignore=shutil.ignore_patterns("__pycache__"),
                )
            environment = dict(os.environ)
            environment.pop("PYTHONPATH", None)
            environment["PYTHONUTF8"] = "1"
            for profile in ("six_runs", "four_runs"):
                result = subprocess.run(
                    [sys.executable, "scripts/set_schedule_profile.py", profile],
                    cwd=destination,
                    env=environment,
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                cfg = load(destination / "config/settings.json")
                # Applying a local profile must not recreate retired cloud triggers.
                workflow = (destination / ".github/workflows/autopost.yml").read_text(encoding="utf-8")
                self.assertNotIn("  schedule:", workflow)
                self.assertNotIn("- cron:", workflow)
                self.assertEqual(cfg["ai"]["monthly_budget_usd"], 4.5)
                self.assertEqual(cfg["editorial"], original_editorial)

    def test_timezone_fallback_without_system_iana_database(self):
        environment = dict(os.environ, PYTHONTZPATH="", PYTHONUTF8="1")
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "from zoneinfo import ZoneInfo; assert ZoneInfo('Asia/Shanghai').key == 'Asia/Shanghai'",
            ],
            env=environment,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_impossible_cron_rejected_before_cloud_deployment(self):
        cfg = load()
        for cron in (
            "99 0 * * *",
            "0 24 * * *",
            "*/0 0 * * *",
            "0 0 0 * *",
            "0 0 * 13 *",
            "0 0 * * 8",
            "0, 0 * * *",
            "50-10 0 * * *",
        ):
            with self.subTest(cron=cron), self.assertRaises(ValueError):
                cfg["schedule"]["cron_utc"] = cron
                validate(cfg)

    def test_valid_cron_ranges_and_steps(self):
        cfg = load()
        for cron in ("17 0,6,12,18 * * *", "0 */4 * * *", "0-30/15 0-23/3 1-31 1-12 0-7"):
            cfg["schedule"]["cron_utc"] = cron
            validate(cfg)

    def test_optional_source_secret_is_explicitly_mapped(self):
        workflow = (ROOT / ".github/workflows/autopost.yml").read_text(encoding="utf-8")
        self.assertIn("SOURCE_NEWS_TOKEN: ${{ secrets.SOURCE_NEWS_TOKEN }}", workflow)


class SourceIsolationTests(unittest.TestCase):
    def test_non_object_item_does_not_discard_valid_siblings(self):
        cfg = load()
        cfg["sources"] = [
            {
                "id": "synthetic",
                "kind": "fixture",
                "enabled": True,
                "url": "https://fixture.example/feed",
                "allowed_domains": ["fixture.example"],
                "trust": 0.9,
                "primary": True,
            }
        ]
        collector = Collector(None, cfg)
        good = news_fixtures(NOW)
        collector.register("fixture", lambda src: [good[0], None, "bad", good[1]])
        with patch("xautoposter.collectors.validate_url"):
            result = collector.collect(NOW)
        self.assertEqual(len(result), 2)
        self.assertEqual(collector.errors, [])

    def test_bad_calendar_item_does_not_discard_valid_siblings(self):
        cfg = load()
        cfg["sources"] = [
            {
                "id": "synthetic",
                "kind": "fixture",
                "enabled": True,
                "url": "https://fixture.example/feed",
                "allowed_domains": ["fixture.example"],
                "trust": 0.9,
                "primary": True,
            }
        ]
        collector = Collector(None, cfg)
        good = news_fixtures(NOW)
        collector.register(
            "fixture",
            lambda src: [
                good[0],
                {**good[1], "published_at": "0001-01-01T00:00:00+23:00"},
                good[2],
            ],
        )
        with patch("xautoposter.collectors.validate_url"):
            self.assertEqual(len(collector.collect(NOW)), 2)
        self.assertEqual(collector.errors, [])


class ConservativeQuotaTests(Base):
    def test_test_suite_faults_ignore_inherited_webhook_environment(self):
        self.buffer.mode = "timeout_absent"
        with (
            patch.dict(os.environ, {"ALERT_WEBHOOK_URL": "https://example.org/operator"}),
            patch("socket.getaddrinfo", side_effect=AssertionError("offline DNS")) as dns,
        ):
            result = self.pipeline.run(NOW)
        self.assertEqual(result["status"], "paused")
        dns.assert_not_called()

    def test_buffer_stops_at_lower_published_free_daily_allowance(self):
        for _ in range(90):
            self.db.reserve_api("buffer", "query", "", 0, NOW)
        http = StubHTTP([])
        self.cfg["buffer"]["quarter_hour_request_budget"] = 100
        client = Buffer("synthetic-key", "org", "chan", http, self.db, self.cfg)
        with self.assertRaises(BudgetExceeded):
            client.query("{}", {}, NOW)
        self.assertEqual(http.calls, [])

    def test_default_fallback_also_uses_lower_allowance(self):
        del self.cfg["buffer"]["daily_request_budget"]
        self.test_buffer_stops_at_lower_published_free_daily_allowance()
