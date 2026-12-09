"""Native PostgreSQL counts and saved diagnostics, in a disposable schema."""

from datetime import timedelta
import importlib.util
import os
from pathlib import Path
import unittest
import uuid

from xautoposter.adaptive_runtime import latest_decision, refresh_decision
from xautoposter.analytics import Store, dated
from xautoposter.content_categories import BASELINE_MIX


@unittest.skipUnless(os.environ.get("TEST_DATABASE_URL") and importlib.util.find_spec("psycopg"),
                     "Needs isolated PostgreSQL TEST_DATABASE_URL")
class InputDiagnosticsPostgresTests(unittest.TestCase):
    def test_native_counts_and_saved_decisions_do_not_blend_providers(self):
        import psycopg
        from psycopg import sql
        from psycopg.rows import dict_row

        conn = psycopg.connect(os.environ["TEST_DATABASE_URL"], autocommit=True, row_factory=dict_row)
        self.addCleanup(conn.close)
        schema = sql.Identifier("input_diagnostics_fixture_" + uuid.uuid4().hex)
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        self.addCleanup(lambda: conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema)))
        conn.execute(sql.SQL("SET search_path TO {},pg_catalog").format(schema))
        conn.execute((Path(__file__).resolve().parents[1] / "xautoposter/analytics_schema.sql").read_text())
        store, now, account = Store(conn, postgres=True), dated("2026-10-22T06:00:00Z"), "1234567890123456789"
        store.register(local_id="native-diagnostic-fixture", account_id=account,
                       x_id="2111000000000000001", identity_basis="owner_csv",
                       text="Synthetic native PostgreSQL input fixture", content_type="ai_news",
                       label_basis="editorial_category_v1", published_at=now - timedelta(hours=80), now=now)
        store.snapshot("native-diagnostic-fixture", "buffer", now - timedelta(hours=8),
                       now - timedelta(hours=8), {"impressions": 1000, "replies": 0},
                       x_id="2111000000000000001")

        csv = refresh_decision(store, account, now, apply=True)
        self.assertEqual(csv["input_diagnostics"]["status"], "other_provider_only")
        self.assertEqual(csv["input_diagnostics"]["snapshot_counts"],
                         {"buffer": 1, "x_official": 0, "csv": 0})
        self.assertEqual(csv["content_mix"], BASELINE_MIX)
        saved = latest_decision(store, account, now)["decision"]
        self.assertEqual(saved["input_diagnostics"], csv["input_diagnostics"])

        buffer = refresh_decision(store, account, now, provider="buffer")
        self.assertEqual(buffer["input_diagnostics"]["status"], "incomplete_conversion_metrics")
        self.assertEqual(buffer["input_diagnostics"]["known_metric_posts"],
                         {"replies": 1, "profile_clicks": 0, "attributed_follows": 0})
        self.assertEqual(buffer["content_mix"], BASELINE_MIX)
        self.assertFalse(store.rows("SELECT * FROM analytics_operations"))
        self.assertEqual(len(store.rows("SELECT * FROM analytics_reports")), 1)


if __name__ == "__main__":
    unittest.main()
