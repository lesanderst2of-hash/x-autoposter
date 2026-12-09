"""Offline session and analytics regression tests; no database or model requests."""

from types import ModuleType
import unittest
from unittest.mock import Mock, patch

from xautoposter.analytics import AnalyticsError
from xautoposter.analytics_cli import cloud_store
from xautoposter.postgres_session import connect_session


class Connection:
    def __init__(self, *, fail_on=None, version=1):
        self.queries, self.closed = [], False
        self.fail_on, self.version = fail_on, version

    def execute(self, sql, params=()):
        self.queries.append((sql, params))
        if sql == self.fail_on:
            raise RuntimeError("fixture_session_setup_failed")
        return self

    def fetchall(self):
        return [{"version": self.version}]

    def close(self):
        self.closed = True


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.driver = ModuleType("psycopg")
        self.driver.connect = Mock()
        self.rows = ModuleType("psycopg.rows")
        self.rows.dict_row = object()
        self.driver.rows = self.rows
        self.patched = patch.dict("sys.modules", {"psycopg": self.driver,
                                                  "psycopg.rows": self.rows})
        self.patched.start()
        self.addCleanup(self.patched.stop)

    def test_invalid_or_insecure_connections_never_contact_driver(self):
        urls = (None, "", "https://db.example/db?sslmode=require",
                "postgresql:///db?sslmode=require", "postgresql://db.example/db",
                "postgresql://db.example:6543/db?sslmode=require",
                "postgresql://db.example:invalid/db?sslmode=require",
                "postgresql://db.example/db?sslmode=disable",
                "postgresql://db.example/db?sslmode=prefer",
                "postgresql://db.example/db?sslmode=require&sslmode=disable")
        for url in urls:
            with self.subTest(url=url), self.assertRaisesRegex(
                    ValueError, "^session_connection_with_tls_required$"):
                connect_session(url)
        self.driver.connect.assert_not_called()

    def test_tls_modes_keep_session_limits_without_selecting_comment_schema(self):
        for mode in ("require", "verify-ca", "verify-full"):
            with self.subTest(mode=mode):
                conn = Connection()
                self.driver.connect.return_value = conn
                url = "postgresql://db.example:5432/app?sslmode=" + mode
                self.assertIs(connect_session(url), conn)
                self.driver.connect.assert_called_with(url, autocommit=True, connect_timeout=10)
                self.assertEqual(conn.queries, [("SET search_path TO pg_catalog", ()),
                                               ("SET statement_timeout='10s'", ()),
                                               ("SET lock_timeout='2s'", ())])
                self.assertFalse(conn.closed)

    def test_failed_session_setup_closes_connection(self):
        for statement in ("SET search_path TO pg_catalog", "SET statement_timeout='10s'",
                          "SET lock_timeout='2s'"):
            with self.subTest(statement=statement):
                conn = Connection(fail_on=statement)
                self.driver.connect.return_value = conn
                with self.assertRaisesRegex(RuntimeError, "fixture_session_setup_failed"):
                    connect_session("postgresql://db.example/app?sslmode=require")
                self.assertTrue(conn.closed)

    def test_analytics_selects_its_installed_schema_on_shared_session(self):
        conn = Connection()
        self.driver.connect.return_value = conn
        store = cloud_store("postgresql://db.example/app?sslmode=require")
        self.assertIs(store.conn, conn)
        self.assertTrue(store.postgres)
        self.assertIs(conn.row_factory, self.rows.dict_row)
        self.assertEqual(conn.queries[-2:], [("SET search_path TO xanalytics,pg_catalog", ()),
                                           ("SELECT version FROM analytics_meta", ())])
        self.assertFalse(conn.closed)

    def test_analytics_missing_schema_closes_session_without_installing(self):
        conn = Connection(version=2)
        self.driver.connect.return_value = conn
        with self.assertRaisesRegex(AnalyticsError, "reviewed_analytics_migration_required"):
            cloud_store("postgresql://db.example/app?sslmode=require")
        self.assertTrue(conn.closed)
        self.assertFalse(any(sql.startswith(("CREATE", "ALTER")) for sql, _ in conn.queries))

    def test_analytics_schema_selection_failure_closes_session(self):
        conn = Connection(fail_on="SET search_path TO xanalytics,pg_catalog")
        self.driver.connect.return_value = conn
        with self.assertRaisesRegex(RuntimeError, "fixture_session_setup_failed"):
            cloud_store("postgresql://db.example/app?sslmode=require")
        self.assertTrue(conn.closed)
