"""The sampler contract against an isolated CI PostgreSQL schema; no provider IO."""

import importlib.util
import os
from pathlib import Path
import unittest
import uuid

import test_analytics_sampler_pacing as pacing
from xautoposter.analytics import Store
from xautoposter.analytics_providers import Options


@unittest.skipUnless(os.environ.get("TEST_DATABASE_URL") and importlib.util.find_spec("psycopg"),
                     "Needs isolated PostgreSQL TEST_DATABASE_URL")
class SamplerPostgresTests(pacing.SamplerPacingTests):
    def setUp(self):
        import psycopg
        from psycopg import sql
        from psycopg.rows import dict_row

        conn = psycopg.connect(os.environ["TEST_DATABASE_URL"], autocommit=True, row_factory=dict_row)
        self.addCleanup(conn.close)
        schema = sql.Identifier("sampler_fixture_" + uuid.uuid4().hex)
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        self.addCleanup(lambda: conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema)))
        conn.execute(sql.SQL("SET search_path TO {},pg_catalog").format(schema))
        conn.execute((Path(__file__).resolve().parents[1] / "xautoposter/analytics_schema.sql").read_text())
        self.store = Store(conn, postgres=True)
        self.options = Options(enabled=True, approval_ref="synthetic PostgreSQL pacing fixture",
                               daily_calls=10, max_posts_per_run=1)


if __name__ == "__main__":
    unittest.main()
