"""Bounded publisher inventory, including recovery after partial registration."""

from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from xautoposter.analytics import AnalyticsError, Store, digest, packed, stamp
from xautoposter.analytics_cli import inventory
from xautoposter.database import Database


NOW = datetime(2026, 10, 18, 8, tzinfo=timezone.utc)
ACCOUNT = "123456789012345678"


class IncrementalInventoryTests(unittest.TestCase):
    def setUp(self):
        self.publisher = Database("sqlite:///:memory:", initialize=True)
        self.addCleanup(self.publisher.close)
        self.store = Store(self.publisher.conn)
        self.store.install_local()

    def seed(self, index, *, status="published", published_at=None):
        published_at = published_at or NOW - timedelta(hours=80) + timedelta(seconds=index)
        post_id = f"published-{index:04d}"
        body = f"Synthetic source-backed inventory record {index}."
        evidence = {
            "news": [{"url": f"https://fixture.example/source/{index}"}],
            "content_category": {"version": 1, "content_type": "ai_news", "native_quote": False,
                                 "label_basis": "editorial_category_v1"},
        }
        post = {
            "id": post_id, "topic_id": digest(post_id), "topic_label": f"Synthetic topic {index}",
            "text": body, "text_hash": digest(body), "evidence_json": packed(evidence),
            "quality_score": 95, "value_score": 90, "generated_at": stamp(published_at),
            "expires_at": stamp(NOW + timedelta(hours=18)), "status": status,
            "run_id": "inventory-fixture", "updated_at": stamp(published_at), "news_ids": [],
        }
        self.assertTrue(self.publisher.add_post(post, published_at))
        self.publisher.update_post(post_id, published_at, buffer_id=f"buffer-{index}",
                                   published_at=stamp(published_at) if status == "published" else None)
        return post_id

    def normal_checkpoint_count(self, post_id):
        return self.store.rows(
            "SELECT COUNT(*) AS n FROM analytics_checkpoints WHERE post_id=? "
            "AND provider IN ('buffer','x_official','csv') AND age_hours IN (24,72,168)",
            (post_id,),
        )[0]["n"]

    def test_hard_limit_is_oldest_first_and_next_run_handles_remaining_rows(self):
        for index in reversed(range(205)):
            self.seed(index)
        result = inventory(self.store, self.publisher, ACCOUNT, NOW, apply=True, new_only=True)
        self.assertEqual(result["published_rows"], 200)
        self.assertEqual(result["batch_limit"], 200)
        ids = [row["id"] for row in self.store.rows("SELECT id FROM analytics_posts ORDER BY id")]
        self.assertEqual(ids, [f"published-{index:04d}" for index in range(200)])
        following = inventory(self.store, self.publisher, ACCOUNT, NOW, apply=True, new_only=True)
        self.assertEqual(following["published_rows"], 5)
        self.assertEqual(len(self.store.rows("SELECT id FROM analytics_posts")), 205)
        self.assertNotIn("source/", json.dumps(following))
        self.assertNotIn("Synthetic source", json.dumps(following))

    def test_completed_rows_require_no_per_post_queries_or_checkpoint_writes(self):
        self.seed(0)
        inventory(self.store, self.publisher, ACCOUNT, NOW, apply=True, new_only=True)
        before = self.publisher.conn.total_changes
        with (patch.object(self.publisher, "rows", wraps=self.publisher.rows) as source_rows,
              patch.object(self.store, "rows", wraps=self.store.rows) as analytics_rows,
              patch.object(self.store, "checkpoints", wraps=self.store.checkpoints) as checkpoints):
            result = inventory(self.store, self.publisher, ACCOUNT, NOW, apply=True, new_only=True)
        self.assertEqual(result["published_rows"], 0)
        self.assertEqual(source_rows.call_count, 1)
        analytics_rows.assert_not_called()
        checkpoints.assert_not_called()
        self.assertEqual(self.publisher.conn.total_changes, before)

    def test_postgres_driver_accepts_incremental_receipt_pattern_as_bound_value(self):
        # Exercise psycopg's real placeholder parser without a connection: SQLite
        # accepts literal percent signs which fail in a parameterized PG query.
        from psycopg._queries import PostgresQuery
        from psycopg.adapt import Transformer

        connection = object()
        captured = []

        def rows(sql, params):
            query = PostgresQuery(Transformer())
            query.convert(sql.replace("?", "%s"), params)
            captured.append((query.query, params))
            return []

        publisher = SimpleNamespace(conn=connection, pg=True, rows=rows)
        store = SimpleNamespace(conn=connection, postgres=True)
        result = inventory(store, publisher, ACCOUNT, NOW, new_only=True)
        self.assertEqual(result["published_rows"], 0)
        self.assertEqual(len(captured), 1)
        query, params = captured[0]
        self.assertEqual(params, (ACCOUNT, '%"delivery_receipt"%'))
        self.assertIn(b"p.evidence_json LIKE $2", query)
        self.assertIn(b"xanalytics.analytics_posts", query)

    def test_registered_row_with_partial_checkpoints_is_revisited_after_failure(self):
        post_id = self.seed(0)
        real_checkpoints = self.store.checkpoints

        def fail_after_one_provider(local_id, provider):
            if provider == "x_official":
                raise RuntimeError("Synthetic interrupted registration")
            return real_checkpoints(local_id, provider)

        with patch.object(self.store, "checkpoints", side_effect=fail_after_one_provider):
            with self.assertRaises(RuntimeError):
                inventory(self.store, self.publisher, ACCOUNT, NOW, apply=True, new_only=True)
        self.assertEqual(self.store.post(post_id)["account_id"], ACCOUNT)
        self.assertEqual(self.normal_checkpoint_count(post_id), 3)
        repaired = inventory(self.store, self.publisher, ACCOUNT, NOW, apply=True, new_only=True)
        self.assertEqual(repaired["published_rows"], 1)
        self.assertEqual(self.normal_checkpoint_count(post_id), 9)
        self.assertEqual(inventory(self.store, self.publisher, ACCOUNT, NOW,
                                   apply=True, new_only=True)["published_rows"], 0)

    def test_unrelated_checkpoint_pairs_do_not_count_toward_the_required_nine(self):
        post_id = self.seed(0)
        inventory(self.store, self.publisher, ACCOUNT, NOW, apply=True, new_only=True)
        self.store.execute("UPDATE analytics_checkpoints SET provider='legacy' WHERE provider='buffer'")
        self.assertEqual(len(self.store.rows("SELECT * FROM analytics_checkpoints")), 9)
        self.assertEqual(self.normal_checkpoint_count(post_id), 6)
        result = inventory(self.store, self.publisher, ACCOUNT, NOW, apply=True, new_only=True)
        self.assertEqual(result["published_rows"], 1)
        self.assertEqual(self.normal_checkpoint_count(post_id), 9)

    def test_incremental_preview_is_readonly_and_does_not_register_queued_content(self):
        self.seed(0)
        for index, status in enumerate(("ready", "queued", "sending", "uncertain", "expired"), 1):
            self.seed(index, status=status)
        before = self.publisher.conn.total_changes
        result = inventory(self.store, self.publisher, ACCOUNT, NOW, new_only=True)
        self.assertEqual(result["published_rows"], 1)
        self.assertEqual(result["mode"], "preview")
        self.assertEqual(self.publisher.conn.total_changes, before)
        self.assertFalse(self.store.rows("SELECT * FROM analytics_posts"))

    def test_equal_timestamps_use_stable_local_id_order(self):
        when = NOW - timedelta(hours=80)
        for index in (3, 1, 2):
            self.seed(index, published_at=when)
        seen = []
        register = self.store.register

        def remember(**row):
            seen.append(row["local_id"])
            return register(**row)

        with patch.object(self.store, "register", side_effect=remember):
            inventory(self.store, self.publisher, ACCOUNT, NOW, apply=True, new_only=True)
        self.assertEqual(seen, ["published-0001", "published-0002", "published-0003"])

    def test_complete_registration_for_another_account_is_not_silently_reused(self):
        self.seed(0)
        other = "223456789012345678"
        inventory(self.store, self.publisher, other, NOW, apply=True)
        before = self.publisher.conn.total_changes
        with self.assertRaisesRegex(AnalyticsError, "published_inventory_conflict"):
            inventory(self.store, self.publisher, ACCOUNT, NOW, apply=True, new_only=True)
        self.assertEqual(self.publisher.conn.total_changes, before)

    def test_explicit_default_inventory_still_audits_existing_metadata(self):
        post_id = self.seed(0)
        inventory(self.store, self.publisher, ACCOUNT, NOW, apply=True, new_only=True)
        self.assertEqual(inventory(self.store, self.publisher, ACCOUNT, NOW)["published_rows"], 1)
        self.publisher.execute("UPDATE posts SET text='Changed synthetic body' WHERE id=?", (post_id,))
        with self.assertRaisesRegex(AnalyticsError, "published_inventory_conflict"):
            inventory(self.store, self.publisher, ACCOUNT, NOW, apply=True)

    def test_incremental_requires_shared_session_and_a_real_boolean_flag(self):
        separate = Store.local(":memory:")
        self.addCleanup(separate.conn.close)
        separate.install_local()
        with self.assertRaisesRegex(AnalyticsError, "shared_connection"):
            inventory(separate, self.publisher, ACCOUNT, NOW, new_only=True)
        with self.assertRaisesRegex(AnalyticsError, "invalid_inventory_mode"):
            inventory(self.store, self.publisher, ACCOUNT, NOW, new_only="true")

    def test_postgres_query_qualifies_only_analytics_without_changing_search_path(self):
        session = object()
        rows = Mock(return_value=[])
        publisher = SimpleNamespace(conn=session, pg=True, rows=rows)
        store = SimpleNamespace(conn=session, postgres=True)
        result = inventory(store, publisher, ACCOUNT, NOW, new_only=True)
        self.assertEqual(result["published_rows"], 0)
        sql, params = rows.call_args.args
        self.assertIn("xanalytics.analytics_posts", sql)
        self.assertIn("xanalytics.analytics_checkpoints", sql)
        self.assertIn("FROM posts p JOIN topics t", sql)
        self.assertIn("LIMIT 200", sql)
        self.assertNotIn("SET ", sql)
        self.assertEqual(params, (ACCOUNT, '%"delivery_receipt"%'))


if __name__ == "__main__":
    unittest.main()
