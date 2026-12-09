"""Real SQLite evidence -> persisted decision -> production selection callback."""

import copy
from datetime import timedelta
import json
import sqlite3
import unittest
from unittest.mock import patch

from xautoposter.adaptive_runtime import (
    PublisherAnalyticsStore, latest_decision, refresh_decision, runtime_options, strategy_loader,
)
from xautoposter.analytics import AnalyticsError, Store, digest, packed, source_metadata, stamp
from xautoposter.analytics_cli import inventory
from xautoposter.content_categories import BASELINE_MIX
from xautoposter.database import Database
from tests.test_adaptive_strategy import ACCOUNT, NOW, legacy_baseline, legacy_decision, report


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.publisher = Database("sqlite:///:memory:", initialize=True)
        self.addCleanup(self.publisher.close)
        self.store = PublisherAnalyticsStore(self.publisher)
        self.store.install_local()  # Test fixture installation; runtime never does this.

    def seed(self, measured=None):
        for row in (measured or report(boost={"ai_news": 5}))["rankings"]:
            self.store.register(
                local_id=row["post_id"], account_id=ACCOUNT, x_id=row["x_id"],
                identity_basis="owner_csv", text="有证据的分类样本。", content_type=row["content_type"],
                label_basis="editorial_category_v1", published_at=row["published_at"], now=NOW,
            )
            self.store.snapshot(row["post_id"], "csv", row["observed_at"], row["source_updated_at"],
                                row["metrics"], x_id=row["x_id"])

    def remember_used_mix(self, decision):
        self.publisher.start_run("last-used", "last-used", NOW)
        self.publisher.finish_run("last-used", "complete", NOW,
                                   {"content_strategy": decision})

    def save_legacy(self, decision):
        report = {"report_kind": "adaptive_content_mix", "account_id": ACCOUNT, "adaptive_strategy": decision}
        raw = packed(report)
        self.store.execute("INSERT INTO analytics_reports VALUES(?,?,?,?,?,?,'not_requested',NULL,NULL)",
                           ("legacy-v1", ACCOUNT, "2026-10-12", stamp(NOW), raw, digest(raw)))
        return raw

    def test_preview_is_readonly_and_missing_evidence_never_changes_mix(self):
        before = self.publisher.conn.total_changes
        decision = refresh_decision(self.store, ACCOUNT, NOW)
        self.assertEqual(decision["mode"], "preview")
        self.assertEqual(decision["status"], "collecting")
        self.assertEqual(decision["content_mix"], BASELINE_MIX)
        self.assertEqual(self.publisher.conn.total_changes, before)
        self.assertFalse(self.store.rows("SELECT * FROM analytics_reports"))

    def test_durable_real_evidence_to_loader_without_network_or_provider_calls(self):
        self.seed()
        load = strategy_loader({}, self.publisher, environ={})
        before_pause = self.publisher.paused()
        decision = load(NOW)
        self.assertEqual(decision["status"], "adjusted")
        self.assertEqual(decision["content_mix"]["ai_news"], 35)
        saved = latest_decision(self.store, ACCOUNT, NOW)
        self.assertEqual(saved["decision"]["id"], decision["id"])
        self.assertEqual(self.publisher.paused(), before_pause)
        self.assertFalse(self.store.rows("SELECT * FROM analytics_operations"))
        self.assertFalse(self.publisher.rows("SELECT * FROM api_usage"))
        self.assertFalse(self.publisher.rows("SELECT * FROM posts"))
        again = load(NOW + timedelta(hours=1))
        self.assertTrue(again["cached"])
        self.assertEqual(again["id"], decision["id"])
        self.assertEqual(len(self.store.rows("SELECT id FROM analytics_reports")), 1)

    def test_new_process_reuses_weekly_state_and_no_identical_evidence_ratcheting(self):
        self.seed()
        first = strategy_loader({}, self.publisher, environ={})(NOW)
        later = strategy_loader({}, self.publisher, environ={})(NOW + timedelta(days=7))
        self.assertEqual(later["status"], "unchanged_evidence")
        self.assertEqual(later["content_mix"], first["content_mix"])
        self.assertEqual(later["last_adjusted_at"], first["last_adjusted_at"])

    def test_legacy_decision_is_not_cached_as_v2_and_transition_is_durable(self):
        self.seed()
        old = legacy_decision()
        raw = self.save_legacy(old)
        later = NOW + timedelta(hours=1)
        with patch("xautoposter.adaptive_strategy._allocate", side_effect=AssertionError("migration allocation")):
            result = refresh_decision(self.store, ACCOUNT, later, apply=True)
        self.assertEqual(result["version"], 2)
        self.assertEqual(result["status"], "taxonomy_changed")
        self.assertFalse(result["cached"])
        self.assertEqual(result["content_mix"], BASELINE_MIX)
        self.assertEqual(result["state"], old["state"])
        saved = latest_decision(self.store, ACCOUNT, later)
        self.assertEqual(saved["decision"]["taxonomy_transition"]["from_id"], old["id"])
        self.assertEqual(self.store.rows("SELECT report_json FROM analytics_reports WHERE id='legacy-v1'")[0]["report_json"], raw)
        cached = refresh_decision(self.store, ACCOUNT, later + timedelta(hours=1), apply=True)
        self.assertTrue(cached["cached"])
        self.assertEqual(cached["id"], result["id"])
        self.assertEqual(cached["state"], old["state"])
        self.assertEqual(len(self.store.rows("SELECT id FROM analytics_reports")), 2)

    def test_incompatible_tighter_bounds_never_persist_a_new_invalid_baseline(self):
        options = {"min_share": 20}
        old = legacy_baseline(options)
        self.save_legacy(old)
        before = self.publisher.conn.total_changes
        with self.assertRaisesRegex(AnalyticsError, "baseline_outside_option_bounds"):
            refresh_decision(self.store, ACCOUNT, NOW + timedelta(hours=1), options=options, apply=True)
        self.assertEqual(self.publisher.conn.total_changes, before)
        self.assertEqual(len(self.store.rows("SELECT id FROM analytics_reports")), 1)
        result = strategy_loader({"adaptive_content": {"account_id": ACCOUNT, "options": options}},
                                 self.publisher, environ={})(NOW + timedelta(hours=1))
        self.assertEqual(result["status"], "baseline_option_bounds_incompatible")
        self.assertEqual(len(self.store.rows("SELECT id FROM analytics_reports")), 1)
        self.assertEqual(latest_decision(self.store, ACCOUNT, NOW + timedelta(hours=1))["decision"]["id"], old["id"])

    def test_invalid_legacy_record_freezes_without_migration_or_older_allowance(self):
        self.seed()
        first = refresh_decision(self.store, ACCOUNT, NOW, apply=True)
        self.remember_used_mix(first)
        old = legacy_decision()
        old["content_mix"]["quote"] = 20
        raw = packed({"report_kind": "adaptive_content_mix", "account_id": ACCOUNT, "adaptive_strategy": old})
        self.store.execute("INSERT INTO analytics_reports VALUES(?,?,?,?,?,?,'not_requested',NULL,NULL)",
                           ("newer-broken-v1", ACCOUNT, "2026-10-12", stamp(NOW + timedelta(minutes=1)), raw, digest(raw)))
        with self.assertRaises(AnalyticsError):
            refresh_decision(self.store, ACCOUNT, NOW + timedelta(hours=1), apply=True)
        frozen = strategy_loader({}, self.publisher, environ={})(NOW + timedelta(hours=1))
        self.assertEqual(frozen["status"], "analytics_unavailable")
        self.assertEqual(frozen["id"], first["id"])
        self.assertEqual(len(self.store.rows("SELECT id FROM analytics_reports")), 2)

    def test_cached_state_is_rejected_if_tampered(self):
        self.seed()
        original = refresh_decision(self.store, ACCOUNT, NOW, apply=True)
        self.remember_used_mix(original)
        saved = self.store.rows("SELECT id,report_json FROM analytics_reports")[0]
        raw = json.loads(saved["report_json"])
        raw["adaptive_strategy"]["id"] = "0" * 64
        self.store.execute("UPDATE analytics_reports SET report_json=? WHERE id=?",
                           (packed(raw), saved["id"]))
        with self.assertRaises(AnalyticsError):
            refresh_decision(self.store, ACCOUNT, NOW + timedelta(hours=1), apply=True)
        frozen = strategy_loader({}, self.publisher, environ={})(NOW + timedelta(hours=1))
        self.assertEqual(frozen["status"], "analytics_unavailable")
        self.assertEqual(frozen["content_mix"], original["content_mix"])

    def test_provider_change_cannot_reset_cooldown_even_within_cache_interval(self):
        self.seed()
        first = refresh_decision(self.store, ACCOUNT, NOW, apply=True)
        changed = refresh_decision(self.store, ACCOUNT, NOW + timedelta(hours=1),
                                   provider="x_official", apply=True)
        self.assertEqual(changed["status"], "scope_mismatch")
        self.assertEqual(changed["content_mix"], first["content_mix"])
        self.assertEqual(changed["last_adjusted_at"], first["last_adjusted_at"])

    def test_latest_pretty_printed_decision_survives_regular_weekly_report(self):
        self.seed()
        original = refresh_decision(self.store, ACCOUNT, NOW, apply=True)
        row = self.store.rows("SELECT id,report_json FROM analytics_reports")[0]
        self.store.execute("UPDATE analytics_reports SET report_json=? WHERE id=?",
                           (json.dumps(json.loads(row["report_json"]), indent=2), row["id"]))
        self.store.execute("INSERT INTO analytics_reports VALUES(?,?,?,?,?,?,'not_requested',NULL,NULL)",
                           ("regular-weekly", ACCOUNT, "2026-10-12", stamp(NOW + timedelta(minutes=1)),
                            packed({"account_id": ACCOUNT, "measured_posts": 100}), "test"))
        found = latest_decision(self.store, ACCOUNT, NOW + timedelta(hours=1))
        self.assertEqual(found["decision"]["id"], original["id"])

    def test_unreadable_newest_report_never_restores_older_adjustment_allowance(self):
        self.seed()
        original = refresh_decision(self.store, ACCOUNT, NOW, apply=True)
        self.remember_used_mix(original)
        self.store.execute("INSERT INTO analytics_reports VALUES(?,?,?,?,?,?,'not_requested',NULL,NULL)",
                           ("broken-newer", ACCOUNT, "2026-10-12", stamp(NOW + timedelta(minutes=1)),
                            "{broken", "test"))
        with self.assertRaisesRegex(AnalyticsError, "saved_report_unreadable"):
            refresh_decision(self.store, ACCOUNT, NOW + timedelta(hours=1), apply=True)
        frozen = strategy_loader({}, self.publisher, environ={})(NOW + timedelta(hours=1))
        self.assertEqual(frozen["status"], "analytics_unavailable")
        self.assertEqual(frozen["content_mix"], original["content_mix"])

    def test_clock_regression_freezes_instead_of_hiding_last_decision(self):
        self.seed()
        first = refresh_decision(self.store, ACCOUNT, NOW, apply=True)
        self.remember_used_mix(first)
        with self.assertRaisesRegex(AnalyticsError, "clock_regression"):
            refresh_decision(self.store, ACCOUNT, NOW - timedelta(minutes=1), apply=True)
        frozen = strategy_loader({}, self.publisher, environ={})(NOW - timedelta(minutes=1))
        self.assertEqual(frozen["content_mix"], first["content_mix"])

    def test_failed_commit_never_activates_unsaved_new_mix(self):
        self.seed()
        execute = self.store.execute

        def fail(sql, params=()):
            if sql.startswith("INSERT INTO analytics_reports"):
                raise sqlite3.OperationalError("synthetic write denied")
            return execute(sql, params)

        with patch.object(self.store, "execute", side_effect=fail):
            with self.assertRaises(sqlite3.OperationalError):
                refresh_decision(self.store, ACCOUNT, NOW, apply=True)
        self.assertFalse(self.store.rows("SELECT * FROM analytics_reports"))

    def test_missing_tables_are_never_installed_by_publisher_callback(self):
        other = Database("sqlite:///:memory:", initialize=True)
        self.addCleanup(other.close)
        self.assertEqual(strategy_loader({}, other, environ={})(NOW)["status"], "analytics_unavailable")
        self.assertFalse(other.rows("SELECT name FROM sqlite_master WHERE name='analytics_meta'"))

    def test_disabled_is_baseline_and_does_not_touch_analytics(self):
        with patch.object(PublisherAnalyticsStore, "rows", side_effect=AssertionError("analytics read")):
            disabled = strategy_loader({"adaptive_content": {"enabled": False}}, self.publisher)(NOW)
        self.assertEqual(disabled["status"], "disabled")
        self.assertEqual(disabled["content_mix"], BASELINE_MIX)

    def test_account_bootstrap_requires_explicit_identity_or_single_registered_account(self):
        self.assertEqual(strategy_loader({}, self.publisher, environ={})(NOW)["status"], "account_not_configured")
        configured = strategy_loader({}, self.publisher, environ={"ANALYTICS_ACCOUNT_ID": ACCOUNT})(NOW)
        self.assertEqual(configured["status"], "collecting")
        self.assertEqual(configured["scope"]["account_id"], ACCOUNT)

    def test_account_and_settings_validation_does_not_read_credentials(self):
        for cfg in ({"adaptive_content": {"enabled": "true"}},
                    {"adaptive_content": {"account_id": "@username"}},
                    {"adaptive_content": {"refresh_hours": 0}},
                    {"adaptive_content": {"options": {"checkpoint_hours": 168}}},
                    {"adaptive_content": {"unexpected": True}},
                    {"adaptive_content": {"options": {"min_posts_per_category": 2}}}):
            with self.subTest(cfg=cfg), self.assertRaises(AnalyticsError):
                runtime_options(cfg)
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(runtime_options({})["options"]["min_posts_per_category"], 20)

    def test_namespace_adapter_never_changes_publishing_search_path(self):
        class Connection:
            def execute(self, sql, params=()):
                self.call = (sql, params)
                return None

        class Publisher:
            pg = True
            conn = Connection()

        store = PublisherAnalyticsStore(Publisher())
        store.execute("SELECT * FROM analytics_posts p JOIN analytics_post_labels l ON l.post_id=p.id WHERE p.account_id=?", (ACCOUNT,))
        sql, params = store.conn.call
        self.assertIn("xanalytics.analytics_posts", sql)
        self.assertIn("xanalytics.analytics_post_labels", sql)
        self.assertNotIn("SET ", sql)
        self.assertEqual(params, (ACCOUNT,))


class InventoryCategoriesTests(unittest.TestCase):
    def test_inventory_pins_verified_form_and_writing_version_without_rewriting_history(self):
        from test_content_categories import FIRST, labeled_post
        from xautoposter.content_strategy import WRITING_VERSION

        store = Store.local(":memory:")
        self.addCleanup(store.conn.close)
        store.install_local()
        row = labeled_post("project_intro", url=FIRST)
        evidence = json.loads(row["evidence_json"])
        evidence["writing_version"] = WRITING_VERSION
        row.update(buffer_id="synthetic-buffer", published_at=stamp(NOW - timedelta(hours=80)),
                   topic="合成项目介绍", text_hash=digest(row["text"]), evidence_json=packed(evidence))

        class Publisher:
            def rows(self, query):
                return [row]

        inventory(store, Publisher(), ACCOUNT, NOW, apply=True)
        registered = store.post(row["id"])
        self.assertEqual(registered["content_type"], "project_intro")
        self.assertEqual(registered["copy_version"], WRITING_VERSION)
        metadata = source_metadata(registered["sources_json"])
        self.assertTrue(metadata["native_quote"])
        self.assertEqual(metadata["quote_id"], "1234567890123456789")
        self.assertIsNone(registered["x_id"])
        evidence["writing_version"] = "later-version-must-not-relabel-history"
        row["evidence_json"] = packed(evidence)
        inventory(store, Publisher(), ACCOUNT, NOW, apply=True)
        self.assertEqual(store.post(row["id"]), registered)

    def test_inventory_never_treats_a_legacy_quote_id_as_actual_publication_form(self):
        from test_quote_publication import approved_post

        store = Store.local(":memory:")
        self.addCleanup(store.conn.close)
        store.install_local()
        row = approved_post()
        evidence = json.loads(row["evidence_json"])
        evidence["content_category"] = {"version": 1, "content_type": "quote", "native_quote": True,
                                         "label_basis": "editorial_category_v1"}
        row.update(buffer_id="synthetic-buffer", published_at=stamp(NOW - timedelta(hours=80)),
                   topic="旧引用标签", text_hash=digest(row["text"]), evidence_json=packed(evidence),
                   quote_id="1234567890123456789")

        class Publisher:
            def rows(self, query):
                return [row]

        inventory(store, Publisher(), ACCOUNT, NOW, apply=True)
        registered = store.post(row["id"])
        self.assertEqual(registered["content_type"], "other")
        metadata = source_metadata(registered["sources_json"])
        self.assertIsNone(metadata["native_quote"])
        self.assertEqual(metadata["publication_form"], "unknown")
        self.assertIsNone(metadata["quote_id"])
        self.assertEqual(metadata["category_legacy"], {"content_type": "quote", "unknown": True})

    def test_pinned_purpose_and_unmodified_source_queries(self):
        store = Store.local(":memory:")
        self.addCleanup(store.conn.close)
        store.install_local()
        evidence = {
            "news": [{"url": "https://www.youtube.com/watch?v=real-source"}],
            "content_category": {"version": 1, "content_type": "tool_review", "native_quote": False,
                                 "label_basis": "editorial_category_v1"},
            "content_strategy": {"id": "a" * 64, "content_mix": BASELINE_MIX},
        }
        row = {"id": "p", "text": "来源测试记录显示了具体效果。", "buffer_id": "buffer-p",
               "published_at": stamp(NOW - timedelta(hours=80)), "topic": "工具测试",
               "text_hash": digest("来源测试记录显示了具体效果。"), "evidence_json": packed(evidence)}
        original = copy.deepcopy(row)

        class Publisher:
            def rows(self, query):
                return [row]

        result = inventory(store, Publisher(), ACCOUNT, NOW, apply=True)
        self.assertEqual(store.post("p")["content_type"], "tool_review")
        self.assertEqual(store.post("p")["label_basis"], "editorial_category_v1")
        self.assertEqual(json.loads(store.post("p")["sources_json"]),
                         {"urls": [], "publication": {"format": "unknown", "quote_id": None}})
        self.assertEqual(result["omitted_source_urls"], 1)
        self.assertEqual(row, original)
        # Automatic decision IDs must never masquerade as manually approved trial IDs.
        self.assertIsNone(store.post("p")["strategy_id"])
        self.assertEqual(inventory(store, Publisher(), ACCOUNT, NOW, apply=True)["published_rows"], 1)
        self.assertEqual(len(store.rows("SELECT * FROM analytics_checkpoints")), 9)

