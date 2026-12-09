import json
import sqlite3
import unittest
from datetime import timedelta
from unittest.mock import patch

from xautoposter.analytics import AnalyticsError, POST_METRICS, Store, analyse, dated, stamp
from xautoposter.analytics_cli import parser, run
from xautoposter.analytics_collection import collection_manifest


NOW = dated("2026-10-18T00:00:00Z")
ACCOUNT = "1234567890123456789"
OTHER_ACCOUNT = "9876543210123456789"
COMPLETE = {"impressions": 100, "replies": 0, "profile_clicks": 0, "attributed_follows": 0}


class CollectionManifestTests(unittest.TestCase):
    def setUp(self):
        self.store = Store.local(":memory:")
        self.store.install_local()
        self.addCleanup(self.store.conn.close)
        self.next_x_id = 2111000000000000000

    def post(self, post_id, *, hours=80, published_at=None, bound=True, checkpoints=True,
             content_type="ai_news", label_basis="editorial_category_v1", account=ACCOUNT):
        self.next_x_id += 1
        published_at = published_at or NOW - timedelta(hours=hours)
        self.store.register(
            local_id=post_id, account_id=account, buffer_id="buffer-" + post_id,
            x_id=str(self.next_x_id) if bound else None,
            identity_basis="owner_csv" if bound else "unresolved",
            text="不可出现在采集清单中的完整原始正文", sources=["https://source.example/private-note"],
            content_type=content_type, label_basis=label_basis, published_at=published_at,
            now=max(NOW, published_at),
        )
        if checkpoints:
            self.store.checkpoints(post_id, "csv")
        return self.store.post(post_id)

    def snapshot(self, post_id, *, hours=72, provider="csv", observed_at=NOW, metrics=None):
        post = self.store.post(post_id)
        return self.store.snapshot(
            post_id, provider, observed_at,
            dated(post["published_at"]) + timedelta(hours=hours),
            COMPLETE if metrics is None else metrics, x_id=post["x_id"],
        )

    def test_empty_store_explains_registration_prerequisite(self):
        result = collection_manifest(self.store, ACCOUNT, NOW)
        self.assertEqual(result["posts"], [])
        self.assertEqual(result["prerequisites"], ["register_published_posts"])
        self.assertEqual(result["counts"], {
            "registered_posts": 0, "posts_in_period": 0, "unresolved_x_ids": 0,
            "waiting": 0, "open": 0, "missed": 0,
        })
        self.assertEqual((result["returned_posts"], result["omitted_posts"]), (0, 0))
        self.assertFalse(result["truncated"])

    def test_identifiers_only_with_unknown_identity_and_unmeasured_csv_template(self):
        known = self.post("known")
        self.post("unknown", bound=False)
        result = collection_manifest(self.store, ACCOUNT, NOW)
        rows = {row["post_id"]: row for row in result["posts"]}
        self.assertEqual(rows["known"]["x_url"], "https://x.com/i/web/status/" + known["x_id"])
        self.assertEqual(rows["known"]["buffer_id"], "buffer-known")
        self.assertFalse(rows["known"]["identity_binding_required"])
        unknown = rows["unknown"]
        self.assertIsNone(unknown["x_id"])
        self.assertIsNone(unknown["x_url"])
        self.assertEqual(unknown["identity_basis"], "unresolved")
        self.assertTrue(unknown["identity_binding_required"])
        self.assertEqual(result["prerequisites"], ["bind_actual_x_post_ids"])
        self.assertEqual(result["counts"]["unresolved_x_ids"], 1)
        for row in rows.values():
            template = row["csv_blank_row"]
            self.assertEqual(template["post_id"], row["post_id"])
            self.assertEqual(template["account_id"], ACCOUNT)
            self.assertEqual(template["x_id"], row["x_id"] or "")
            self.assertEqual(set(template), set(result["csv_columns"]))
            for field in (*POST_METRICS, "source_updated_at", "observed_at"):
                self.assertEqual(template[field], "")
            self.assertIsNone(row["existing_snapshot"])
            self.assertEqual(row["collection_state"], "no_snapshot")
        serialized = json.dumps(result, ensure_ascii=False)
        self.assertNotIn("完整原始正文", serialized)
        self.assertNotIn("source.example", serialized)
        self.assertNotIn("sources_json", serialized)

    def test_measured_zero_is_complete_and_missing_remains_unknown(self):
        for post_id in ("zero", "missing", "no-exposure"):
            self.post(post_id)
        self.snapshot("zero")
        self.snapshot("missing", metrics={"impressions": 100, "replies": 0, "profile_clicks": 0})
        self.snapshot("no-exposure", metrics={**COMPLETE, "impressions": 0})
        rows = {row["post_id"]: row for row in collection_manifest(self.store, ACCOUNT, NOW)["posts"]}
        self.assertEqual(rows["zero"]["collection_state"], "complete_fields")
        zero = rows["zero"]["existing_snapshot"]
        self.assertTrue(zero["required_metrics_complete"])
        self.assertEqual(zero["metrics"]["attributed_follows"], 0)
        missing = rows["missing"]["existing_snapshot"]
        self.assertEqual(rows["missing"]["collection_state"], "missing_fields")
        self.assertIsNone(missing["metrics"]["attributed_follows"])
        self.assertEqual(missing["missing_required_metrics"], ["attributed_follows"])
        no_exposure = rows["no-exposure"]["existing_snapshot"]
        self.assertTrue(no_exposure["required_metrics_complete"])
        self.assertFalse(no_exposure["positive_impressions"])
        self.assertTrue(zero["positive_impressions"])
        self.assertEqual(rows["zero"]["csv_blank_row"]["attributed_follows"], "")

    def test_due_and_deadline_are_inclusive_with_microsecond_boundaries(self):
        self.post("due", hours=72)
        self.post("deadline", hours=96)
        self.post("waiting", published_at=NOW - timedelta(hours=72) + timedelta(microseconds=1))
        self.post("missed", published_at=NOW - timedelta(hours=96, microseconds=1))
        result = collection_manifest(self.store, ACCOUNT, NOW)
        rows = {row["post_id"]: row for row in result["posts"]}
        self.assertEqual({key: row["window_status"] for key, row in rows.items()}, {
            "due": "open", "deadline": "open", "waiting": "waiting", "missed": "missed",
        })
        self.assertEqual((result["counts"]["open"], result["counts"]["waiting"],
                          result["counts"]["missed"]), (2, 1, 1))
        self.assertEqual(rows["due"]["due_at"], stamp(NOW))
        self.assertEqual(rows["deadline"]["deadline"], stamp(NOW))
        for row in rows.values():
            self.assertTrue(row["checkpoint"]["matches_expected_window"])
            self.assertEqual(dated(row["deadline"]) - dated(row["due_at"]), timedelta(hours=24))

    def test_bounded_order_keeps_current_windows_ahead_of_old_missed_work(self):
        for post_id, hours in (
            ("missed-old", 240), ("waiting-new", 1), ("open-new", 75),
            ("missed-recent", 97), ("waiting-due", 71), ("open-tie-b", 95), ("open-tie-a", 95),
        ):
            self.post(post_id, hours=hours)
        first = collection_manifest(self.store, ACCOUNT, NOW, limit=4)
        self.assertEqual([row["post_id"] for row in first["posts"]],
                         ["open-tie-a", "open-tie-b", "open-new", "waiting-due"])
        self.assertTrue(first["truncated"])
        self.assertEqual((first["counts"]["posts_in_period"], first["omitted_posts"]), (7, 3))
        self.assertEqual(first, collection_manifest(self.store, ACCOUNT, NOW, limit=4))
        all_rows = collection_manifest(self.store, ACCOUNT, NOW)["posts"]
        self.assertEqual([row["post_id"] for row in all_rows[-2:]], ["missed-recent", "missed-old"])
        recent = collection_manifest(self.store, ACCOUNT, NOW, days=4)
        self.assertEqual(recent["counts"]["posts_in_period"], 5)
        self.assertEqual(recent["counts"]["missed"], 0)
        self.assertFalse(recent["truncated"])

    def test_latest_label_as_of_now_is_exact_and_legacy_categories_are_explicit(self):
        self.post("relabeled", content_type="question", label_basis="unknown")
        self.store.label("relabeled", ACCOUNT, "tool_share", "topic", "old", NOW - timedelta(days=1))
        same_time = NOW - timedelta(hours=1)
        versions = {}
        for kind, basis in (("hot_take", "owner-review"), ("life_discussion", "owner-reviewed-later")):
            version = self.store.label("relabeled", ACCOUNT, kind, "topic", basis, same_time)
            versions[version] = (kind, basis)
        self.store.label("relabeled", ACCOUNT, "ai_news", "topic", "future", NOW + timedelta(hours=1))
        self.post("format", content_type="ai_news", label_basis="format_heuristic_v1_not_manual_category")
        for kind in ("tool_share", "question", "other"):
            self.post(kind, content_type=kind, label_basis="unknown")
        rows = {row["post_id"]: row for row in collection_manifest(self.store, ACCOUNT, NOW)["posts"]}
        relabeled = rows["relabeled"]
        self.assertEqual((relabeled["content_type"], relabeled["label_basis"]), versions[max(versions)])
        self.assertEqual(relabeled["label_created_at"], stamp(same_time))
        self.assertFalse(relabeled["category_review_required"])
        self.assertEqual(self.store.post("relabeled")["content_type"], "question")
        self.assertEqual(rows["format"]["content_type"], "ai_news")
        self.assertEqual(rows["format"]["label_basis"], "format_heuristic_v1_not_manual_category")
        self.assertEqual(rows["format"]["category_review_reasons"], ["legacy_format_category"])
        for kind in ("tool_share", "question", "other"):
            self.assertEqual(rows[kind]["content_type"], kind)
            self.assertEqual(rows[kind]["label_basis"], "unknown")
            self.assertTrue(rows[kind]["category_review_required"])
            self.assertEqual(rows[kind]["category_review_reasons"], ["purpose_category_required"])

    def test_format_heuristic_version_never_establishes_editorial_purpose(self):
        self.post("future-format", content_type="tool_review", label_basis="format_heuristic_v2")
        row = collection_manifest(self.store, ACCOUNT, NOW)["posts"][0]
        self.assertEqual(row["content_type"], "tool_review")
        self.assertEqual(row["label_basis"], "format_heuristic_v2")
        self.assertTrue(row["category_review_required"])
        self.assertEqual(row["category_review_reasons"], ["legacy_format_category"])

    def test_account_and_publication_period_are_scoped_without_leaking_other_posts(self):
        self.post("current")
        self.post("cutoff", hours=28 * 24)
        self.post("older", hours=28 * 24 + 1)
        self.post("future", hours=-1)
        self.post("another-account", account=OTHER_ACCOUNT, bound=False)
        result = collection_manifest(self.store, ACCOUNT, NOW)
        self.assertEqual({row["post_id"] for row in result["posts"]}, {"current", "cutoff"})
        self.assertEqual(result["counts"]["registered_posts"], 4)
        self.assertEqual(result["counts"]["posts_in_period"], 2)
        self.assertEqual(result["counts"]["unresolved_x_ids"], 0)
        empty_period = collection_manifest(self.store, ACCOUNT, NOW, days=1)
        self.assertEqual(empty_period["prerequisites"], ["no_published_posts_in_period"])
        self.assertNotIn("another-account", json.dumps(result))

    def test_snapshot_selection_matches_analyse_not_checkpoint_or_latest_lifetime(self):
        self.post("measured", hours=120)
        later = self.snapshot("measured", hours=90)
        earliest = self.snapshot("measured", hours=72, metrics={"impressions": 200, "replies": 0})
        self.snapshot("measured", hours=71, metrics={"impressions": 10})
        self.snapshot("measured", hours=72, provider="buffer")
        self.snapshot("measured", hours=97)
        self.snapshot("measured", hours=120)
        self.post("future-observation", hours=120)
        self.snapshot("future-observation", observed_at=NOW + timedelta(hours=1))
        self.post("no-valid-age", hours=120)
        self.snapshot("no-valid-age", hours=24)
        self.snapshot("no-valid-age", hours=96.001)
        result = collection_manifest(self.store, ACCOUNT, NOW)
        rows = {row["post_id"]: row for row in result["posts"]}
        measured = rows["measured"]
        self.assertEqual(measured["window_status"], "missed")
        self.assertEqual(measured["existing_snapshot"]["id"], earliest)
        self.assertEqual(measured["checkpoint"]["snapshot_id"], later)
        self.assertEqual(measured["collection_state"], "missing_fields")
        self.assertEqual(measured["existing_snapshot"]["observed_at"], stamp(NOW))
        self.assertIsNone(rows["future-observation"]["existing_snapshot"])
        self.assertIsNone(rows["no-valid-age"]["existing_snapshot"])
        report = analyse(self.store, ACCOUNT, NOW, provider="csv", age_hours=72)
        self.assertEqual(report["measured_posts"], 1)
        self.assertEqual(report["rankings"][0]["snapshot_id"], earliest)
        self.assertEqual(measured["existing_snapshot"]["metrics"], report["rankings"][0]["metrics"])

    def test_only_csv_72_hour_checkpoint_is_reported_and_missing_is_not_created(self):
        self.post("missing", checkpoints=False)
        self.store.checkpoints("missing", "buffer")
        self.post("wrong-window")
        self.store.execute(
            "UPDATE analytics_checkpoints SET due_at=? WHERE post_id=? AND age_hours=72",
            (stamp(NOW), "wrong-window"),
        )
        before = self.store.conn.total_changes
        rows = {row["post_id"]: row for row in collection_manifest(self.store, ACCOUNT, NOW)["posts"]}
        self.assertIsNone(rows["missing"]["checkpoint"])
        self.assertFalse(rows["wrong-window"]["checkpoint"]["matches_expected_window"])
        self.assertEqual(self.store.conn.total_changes, before)
        self.assertEqual(self.store.rows(
            "SELECT * FROM analytics_checkpoints WHERE post_id=? AND provider='csv'", ("missing",),
        ), [])

    def test_options_reject_invalid_account_dates_and_unbounded_ranges(self):
        for days in (0, 91, True, 1.0, "28", None):
            with self.subTest(days=days), self.assertRaisesRegex(AnalyticsError, "invalid_collection_days"):
                collection_manifest(self.store, ACCOUNT, NOW, days=days)
        for limit in (0, 501, True, 200.0, "200", None):
            with self.subTest(limit=limit), self.assertRaisesRegex(AnalyticsError, "invalid_collection_limit"):
                collection_manifest(self.store, ACCOUNT, NOW, limit=limit)
        for account in ("@owner", "0", 123):
            with self.subTest(account=account), self.assertRaises(AnalyticsError):
                collection_manifest(self.store, account, NOW)
        with self.assertRaises(AnalyticsError):
            collection_manifest(self.store, ACCOUNT, NOW.replace(tzinfo=None))
        for days, limit in ((1, 1), (90, 500)):
            self.assertEqual(collection_manifest(self.store, ACCOUNT, NOW, days=days, limit=limit)["posts"], [])

    def test_only_four_evidence_tables_are_read_without_text_or_mutations(self):
        self.post("read-only")
        self.store.label("read-only", ACCOUNT, "hot_take", "topic", "owner-reviewed", NOW)
        self.snapshot("read-only")
        before = self.store.conn.total_changes
        self.store.conn.execute("PRAGMA query_only=ON")
        reads = set()
        forbidden = []

        def authorize(action, table, column, database, trigger):
            if action == sqlite3.SQLITE_READ:
                reads.add((table, column))
                return sqlite3.SQLITE_OK
            if action not in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION):
                forbidden.append(action)
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        self.store.conn.set_authorizer(authorize)
        with patch.object(Store, "install_local", side_effect=AssertionError("no DDL")), \
                patch("xautoposter.transport.HTTP.json", side_effect=AssertionError("no API")):
            result = collection_manifest(self.store, ACCOUNT, NOW)
        self.store.conn.set_authorizer(None)
        self.assertEqual(result["api_calls"], 0)
        self.assertEqual(result["database_writes"], 0)
        self.assertEqual(self.store.conn.total_changes, before)
        self.assertEqual(forbidden, [])
        self.assertEqual({table for table, column in reads}, {
            "analytics_posts", "analytics_post_labels", "analytics_snapshots", "analytics_checkpoints",
        })
        self.assertTrue({"text", "text_hash", "sources_json"}.isdisjoint({column for table, column in reads}))

    def test_missing_schema_is_not_initialized(self):
        store = Store.local(":memory:")
        self.addCleanup(store.conn.close)
        with patch.object(Store, "install_local", side_effect=AssertionError("no DDL")), \
                self.assertRaises(sqlite3.OperationalError):
            collection_manifest(store, ACCOUNT, NOW)
        self.assertEqual(store.rows("SELECT name FROM sqlite_master WHERE type='table'"), [])
        self.assertEqual(store.conn.total_changes, 0)

    def test_cli_collection_matches_manifest_with_no_api_config_or_schema_changes(self):
        self.post("cli", bound=False, checkpoints=False)
        before = self.store.conn.total_changes
        self.store.conn.execute("PRAGMA query_only=ON")
        defaults = parser().parse_args(["--account", ACCOUNT, "collection"])
        self.assertEqual((defaults.days, defaults.limit), (28, 200))
        args = parser().parse_args(["--account", ACCOUNT, "collection", "--days", "7", "--limit", "1"])
        with patch.object(Store, "install_local", side_effect=AssertionError("no DDL")), \
                patch("xautoposter.transport.HTTP.json", side_effect=AssertionError("no API")), \
                patch("xautoposter.config.load", side_effect=AssertionError("no config")):
            self.assertEqual(run(args, self.store, NOW),
                             collection_manifest(self.store, ACCOUNT, NOW, days=7, limit=1))
            for flag, value in (("--days", "0"), ("--days", "91"), ("--limit", "0"), ("--limit", "501")):
                bad = parser().parse_args(["--account", ACCOUNT, "collection", flag, value])
                with self.subTest(flag=flag, value=value), self.assertRaises(AnalyticsError):
                    run(bad, self.store, NOW)
        self.assertEqual(self.store.conn.total_changes, before)
        self.assertEqual(self.store.rows("SELECT * FROM analytics_checkpoints"), [])


if __name__ == "__main__":
    unittest.main()
