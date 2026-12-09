import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from xautoposter.analytics import (
    AnalyticsError,
    Store,
    analyse,
    dated,
    import_csv,
    metric_values,
    parse_csv,
    per_thousand,
    source_metadata,
    x_id_from_url,
)

NOW = dated("2026-10-18T00:00:00Z")
ACCOUNT = "1234567890123456789"


class AnalyticsTests(unittest.TestCase):
    def setUp(self):
        self.store = Store.local(":memory:")
        self.store.install_local()
        self.addCleanup(self.store.conn.close)
        self.post()

    def post(self, id="p1", xid="2111000000000000001", hours=30, **fields):
        data = dict(
            local_id=id,
            account_id=ACCOUNT,
            x_id=xid,
            identity_basis="owner_csv",
            text="这款工具支持完整导出。你最想保留什么？",
            published_at=NOW - timedelta(hours=hours),
            content_type="tool_share",
            topic="工具",
            now=NOW,
        )
        data.update(fields)
        self.store.register(**data)
        return self.store.post(id)

    def snap(self, **metrics):
        return self.store.snapshot(
            "p1", "csv", NOW, NOW - timedelta(hours=5), metrics, x_id="2111000000000000001"
        )

    def csv(self, extra="", impressions="1000", account=ACCOUNT):
        return (
            "post_id,account_id,x_id,source_updated_at,observed_at,impressions,likes\n"
            f"p1,{account},2111000000000000001,2026-10-17T19:00:00Z,2026-10-18T00:00:00Z,{impressions},12\n"
            + extra
        ).encode()

    def test_install_does_not_reset_history(self):
        self.snap(likes=5)
        self.store.install_local()
        self.assertEqual(len(self.store.rows("SELECT * FROM analytics_snapshots")), 1)

    def test_metrics_unknown_distinct_zero(self):
        self.assertIsNone(metric_values({"likes": 0})["impressions"])
        self.assertEqual(metric_values({"likes": 0})["likes"], 0)
        self.assertIsNone(per_thousand(metric_values({"impressions": 0, "likes": 1}))["likes"])

    def test_bad_metrics_rejected(self):
        for value in (-1, True, 1.1, float("nan"), 2**53, "1"):
            with self.subTest(value=value), self.assertRaises(AnalyticsError):
                metric_values({"likes": value})
        with self.assertRaises(AnalyticsError):
            metric_values({"views": 100})

    def test_post_identity_and_content_immutable(self):
        self.assertFalse(
            self.store.register(
                local_id="p1",
                account_id=ACCOUNT,
                x_id="2111000000000000001",
                identity_basis="owner_csv",
                text="这款工具支持完整导出。你最想保留什么？",
                published_at=NOW - timedelta(hours=30),
                content_type="tool_share",
                topic="工具",
                now=NOW,
            )
        )
        with self.assertRaises(AnalyticsError):
            self.post(text="已改变")

    def test_versioned_labels_preserve_original_and_historical_view(self):
        self.snap(impressions=1000, likes=12)
        self.store.label(
            "p1", ACCOUNT, "hot_take", "热点", "owner-reviewed-v1", NOW + timedelta(hours=1)
        )
        old = analyse(self.store, ACCOUNT, NOW, provider="csv")
        new = analyse(self.store, ACCOUNT, NOW + timedelta(hours=2), provider="csv")
        self.assertEqual(old["rankings"][0]["content_type"], "other")
        self.assertEqual(old["rankings"][0]["legacy_content_type"], "tool_share")
        self.assertTrue(old["rankings"][0]["legacy_category_unknown"])
        self.assertEqual(new["rankings"][0]["content_type"], "hot_take")
        self.assertEqual(self.store.post("p1")["content_type"], "tool_share")
        with self.assertRaises(AnalyticsError):
            self.store.label("p1", "999", "hot_take", "热点", "wrong account", NOW)

    def test_publication_form_is_independent_of_single_content_count(self):
        self.snap(impressions=1000, replies=0)
        self.post("p2", "2111000000000000002", content_type="project_intro",
                  label_basis="editorial_category_v2", publication_form="native_quote", quote_id="123456789")
        self.store.snapshot("p2", "csv", NOW, NOW - timedelta(hours=5),
                            {"impressions": 1000, "replies": 2}, x_id="2111000000000000002")
        result = analyse(self.store, ACCOUNT, NOW, provider="csv")
        self.assertEqual(result["category_version"], 2)
        self.assertEqual(sum(row["sample_count"] for row in result["content_types"]), 2)
        self.assertEqual({row["label"]: row["sample_count"] for row in result["publication_forms"]},
                         {"native_quote": 1, "unknown": 1})
        project = next(row for row in result["rankings"] if row["post_id"] == "p2")
        self.assertTrue(project["native_quote"])
        self.assertEqual(project["content_type"], "project_intro")
        self.assertEqual(project["quote_id"], "123456789")
        self.assertNotEqual(project["x_id"], project["quote_id"])
        self.assertIsNone(project["per_1000"]["profile_clicks"])
        self.assertIsNone(project["per_1000"]["attributed_follows"])

    def test_legacy_quote_label_and_url_cannot_establish_native_format(self):
        self.post("p2", "2111000000000000002", content_type="quote", label_basis="editorial_category_v1",
                  sources=["https://x.com/i/web/status/123456789"])
        self.store.snapshot("p2", "csv", NOW, NOW - timedelta(hours=5),
                            {"impressions": 1000, "replies": 2}, x_id="2111000000000000002")
        row = analyse(self.store, ACCOUNT, NOW, provider="csv")["rankings"][0]
        self.assertEqual(row["content_type"], "other")
        self.assertEqual(row["legacy_content_type"], "quote")
        self.assertTrue(row["legacy_category_unknown"])
        self.assertIsNone(row["native_quote"])
        self.assertIsNone(row["quote_id"])

    def test_explicit_manual_category_overrides_legacy_envelope_but_keeps_form(self):
        self.post("p2", "2111000000000000002", content_type="other",
                  publication_form="native_quote", quote_id="123456789",
                  category_legacy={"content_type": "quote", "unknown": True})
        self.store.snapshot("p2", "csv", NOW, NOW - timedelta(hours=5),
                            {"impressions": 1000, "replies": 2}, x_id="2111000000000000002")
        old = analyse(self.store, ACCOUNT, NOW, provider="csv")["rankings"][0]
        self.assertEqual(old["legacy_content_type"], "quote")
        self.store.label("p2", ACCOUNT, "other", "未分类", "owner-review-v2", NOW + timedelta(hours=1))
        labeled = analyse(self.store, ACCOUNT, NOW + timedelta(hours=2), provider="csv")["rankings"][0]
        self.assertIsNone(labeled["legacy_content_type"])
        self.assertFalse(labeled["legacy_category_unknown"])
        self.assertTrue(labeled["native_quote"])
        self.assertEqual(labeled["content_type"], "other")

    def test_publication_metadata_validation_preserves_unknown_and_explicit_standalone(self):
        self.assertFalse(source_metadata({"urls": [], "publication": {"format": "standalone", "quote_id": None}})["native_quote"])
        for publication in ({"format": "native_quote", "quote_id": 123},
                            {"format": "native_quote", "quote_id": "0"},
                            {"format": "standalone", "quote_id": "123"}):
            with self.subTest(publication=publication):
                self.assertIsNone(source_metadata({"urls": [], "publication": publication})["native_quote"])
        for fields in ({"publication_form": "native_quote"}, {"publication_form": "standalone", "quote_id": "123"},
                       {"quote_id": "123"}, {"publication_form": "native_quote", "quote_id": 123}):
            with self.subTest(fields=fields), self.assertRaises(AnalyticsError):
                self.post("bad", "2111000000000000009", **fields)

    def test_source_url_no_credential(self):
        for u in [
            "http://example.com",
            "https://user:pass@example.com",
            "https://example.com?token=private",
        ]:
            with self.subTest(url=u), self.assertRaises(AnalyticsError):
                self.post("p2", "2111000000000000002", sources=[u])

    def test_x_url_strict(self):
        self.assertEqual(x_id_from_url("https://x.com/i/web/status/123"), "123")
        for u in [
            "https://x.com.evil.com/u/status/123",
            "http://x.com/u/status/123",
            "https://x.com/u/status/123?token=x",
            "https://x.com/u/status/not-id",
        ]:
            with self.subTest(url=u), self.assertRaises(AnalyticsError):
                x_id_from_url(u)

    def test_snapshot_dedupe_and_conflict(self):
        one = self.snap(likes=5)
        self.assertEqual(one, self.snap(likes=5))
        with self.assertRaisesRegex(AnalyticsError, "conflict"):
            self.snap(likes=6)
        self.assertEqual(len(self.store.rows("SELECT * FROM analytics_snapshots")), 1)

    def test_snapshot_wrong_identity_or_time(self):
        for xid, observed, source in [
            ("2", NOW, NOW),
            ("2111000000000000001", NOW, NOW + timedelta(seconds=1)),
            ("2111000000000000001", NOW, NOW - timedelta(days=2)),
        ]:
            with self.subTest(xid=xid), self.assertRaises(AnalyticsError):
                self.store.snapshot("p1", "csv", observed, source, {}, x_id=xid)

    def test_checkpoint_uses_source_age_not_fetch_time(self):
        self.store.checkpoints("p1", "buffer")
        self.store.snapshot(
            "p1", "buffer", NOW, NOW - timedelta(hours=10), {"likes": 1}, x_id="2111000000000000001"
        )
        self.assertEqual(
            self.store.rows("SELECT status FROM analytics_checkpoints WHERE age_hours=24")[0][
                "status"
            ],
            "pending",
        )
        self.store.snapshot(
            "p1", "buffer", NOW, NOW - timedelta(hours=5), {"likes": 2}, x_id="2111000000000000001"
        )
        self.assertEqual(
            self.store.rows("SELECT status FROM analytics_checkpoints WHERE age_hours=24")[0][
                "status"
            ],
            "complete",
        )

    def test_all_three_windows_and_missed_are_explicit(self):
        self.store.checkpoints("p1", "csv")
        plan = self.store.plan(ACCOUNT, "csv", NOW + timedelta(days=10))
        self.assertEqual(len(plan["missed"]), 3)
        self.assertEqual({r["age_hours"] for r in plan["missed"]}, {24, 72, 168})

    def test_reservation_crash_stops_future_requests(self):
        self.store.checkpoints("p1", "csv")
        r = self.store.plan(ACCOUNT, "csv", NOW)["due"][0]
        op = self.store.reserve_checkpoint(
            r, NOW, max_calls=1, max_reserved_usd=0.01, call_reserve_usd=0.01
        )
        self.assertEqual(self.store.plan(ACCOUNT, "csv", NOW)["stopped"][0]["id"], op)
        with self.assertRaises(AnalyticsError):
            self.store.reserve_checkpoint(
                r, NOW, max_calls=10, max_reserved_usd=1, call_reserve_usd=0.01
            )
        self.store.resolve_stop(op, "provider request reconciled; no automatic retry", NOW)
        self.assertFalse(self.store.plan(ACCOUNT, "csv", NOW)["stopped"])
        self.assertFalse(self.store.plan(ACCOUNT, "csv", NOW)["due"])

    def test_reservation_zero_limit_and_daily_limit(self):
        self.store.checkpoints("p1", "csv")
        r = self.store.plan(ACCOUNT, "csv", NOW)["due"][0]
        with self.assertRaises(AnalyticsError):
            self.store.reserve_checkpoint(
                r, NOW, max_calls=0, max_reserved_usd=0, call_reserve_usd=0
            )
        op = self.store.reserve_checkpoint(
            r, NOW, max_calls=1, max_reserved_usd=0.01, call_reserve_usd=0.01
        )
        self.store.finish(op, "success", NOW)
        with self.assertRaisesRegex(AnalyticsError, "already_attempted"):
            self.store.reserve_checkpoint(
                r, NOW, max_calls=10, max_reserved_usd=1, call_reserve_usd=0.01
            )

    def test_sync_allowance_is_scoped_to_approved_provider(self):
        self.store.execute(
            "INSERT INTO analytics_operations VALUES('weekly',?,'openai','weekly_advice',?,NULL,'reserved',.5,NULL,NULL,NULL)",
            (ACCOUNT, NOW.isoformat()),
        )
        self.store.checkpoints("p1", "buffer")
        row = self.store.plan(ACCOUNT, "buffer", NOW)["due"][0]
        op = self.store.reserve_checkpoint(
            row, NOW, max_calls=1, max_reserved_usd=0, call_reserve_usd=0
        )
        self.assertTrue(op)

    def test_csv_preview_and_idempotent_import(self):
        self.assertEqual(
            import_csv(self.store, self.csv(), "posts", ACCOUNT, NOW)["mode"], "preview"
        )
        self.assertFalse(self.store.rows("SELECT * FROM analytics_snapshots"))
        for _ in range(2):
            import_csv(self.store, self.csv(), "posts", ACCOUNT, NOW, apply=True)
        self.assertEqual(len(self.store.rows("SELECT * FROM analytics_snapshots")), 1)

    def test_csv_conflict_all_or_nothing(self):
        self.snap(impressions=1000, likes=12)
        with self.assertRaises(AnalyticsError):
            import_csv(self.store, self.csv(impressions="1001"), "posts", ACCOUNT, NOW, apply=True)
        self.assertEqual(len(self.store.rows("SELECT * FROM analytics_snapshots")), 1)

    def test_csv_wrong_account_and_formula(self):
        with self.assertRaises(AnalyticsError):
            import_csv(self.store, self.csv(account="999"), "posts", ACCOUNT, NOW, apply=True)
        for value in ("=SUM(1+2)", "NaN", "12.5", "-1", "true", "1,000"):
            with self.subTest(value=value), self.assertRaises(AnalyticsError):
                parse_csv(self.csv(impressions=value), "posts", NOW)

    def test_csv_invalid_date_and_duplicate_columns(self):
        with self.assertRaises(AnalyticsError):
            parse_csv(self.csv().replace(b"10-17T19", b"02-30T19"), "posts", NOW)
        with self.assertRaises(AnalyticsError):
            parse_csv(self.csv().replace(b",likes\n", b",impressions\n"), "posts", NOW)

    def test_csv_empty_is_unknown_not_zero(self):
        r = parse_csv(self.csv(impressions=""), "posts", NOW)[0]
        self.assertIsNone(r["metrics"]["impressions"])
        self.assertIsNone(r["metrics"]["quotes"])

    def test_daily_account_data_not_post_attribution(self):
        raw = f"account_id,day,observed_at,impressions,net_follows\n{ACCOUNT},2026-10-17,2026-10-18T00:00:00Z,2000,-2\n".encode()
        import_csv(self.store, raw, "account", ACCOUNT, NOW, apply=True)
        self.snap(impressions=1000, likes=10)
        r = analyse(self.store, ACCOUNT, NOW, provider="csv")
        self.assertEqual(r["account_daily"][0]["metrics"]["net_follows"], -2)
        self.assertIsNone(r["rankings"][0]["metrics"]["attributed_follows"])
        self.assertEqual(r["account_daily"][0]["metrics"]["impressions"], 2000)

    def test_same_window_earliest_snapshot_and_provider(self):
        self.snap(impressions=1000, likes=20)
        self.store.snapshot(
            "p1", "csv", NOW, NOW, {"impressions": 2000, "likes": 21}, x_id="2111000000000000001"
        )
        r = analyse(self.store, ACCOUNT, NOW, provider="csv")
        self.assertEqual(r["rankings"][0]["per_1000"]["likes"], 20)
        self.assertEqual(r["rankings"][0]["actual_age_hours"], 25)
        self.assertEqual(analyse(self.store, ACCOUNT, NOW, provider="buffer")["measured_posts"], 0)

    def test_future_observation_not_used_for_historical_analysis(self):
        self.store.snapshot(
            "p1",
            "csv",
            NOW + timedelta(days=1),
            NOW - timedelta(hours=5),
            {"likes": 1},
            x_id="2111000000000000001",
        )
        self.assertEqual(analyse(self.store, ACCOUNT, NOW, provider="csv")["measured_posts"], 0)

    def test_buffer_missing_quotes_does_not_prevent_like_comparison(self):
        self.store.snapshot(
            "p1",
            "buffer",
            NOW,
            NOW - timedelta(hours=5),
            {"likes": 10, "replies": 2, "reposts": 3, "impressions": 1000},
            x_id="2111000000000000001",
        )
        r = analyse(self.store, ACCOUNT, NOW, provider="buffer")
        self.assertEqual(r["comparable_posts"], 1)
        self.assertIsNone(r["rankings"][0]["interactions"])
        self.assertEqual(r["content_types"][0]["per_1000"]["likes"], 10)
        self.assertEqual(r["conclusion"], "insufficient")

    def test_five_purpose_categories_preserve_legacy_labels(self):
        for index, category in enumerate(
            ("ai_news", "hot_take", "tool_review", "life_discussion", "quote")
        ):
            self.post("category-" + category, str(300 + index), content_type=category)
        rows = self.store.rows("SELECT content_type FROM analytics_posts")
        self.assertEqual(
            {row["content_type"] for row in rows},
            {"ai_news", "hot_take", "tool_review", "life_discussion", "quote", "tool_share"},
        )
        self.assertEqual(self.store.post("p1")["content_type"], "tool_share")

    def test_growth_rates_use_metric_specific_denominators_and_unknown_stays_unknown(self):
        self.store.label("p1", ACCOUNT, "tool_review", "有记录的工具实测", "owner-review", NOW)
        self.snap(impressions=100, likes=0, replies=10, profile_clicks=2, attributed_follows=1)
        samples = [
            {"impressions": 9900, "likes": 9000, "replies": 0,
             "profile_clicks": 0, "attributed_follows": 0},
            {"impressions": 50000, "likes": 30000, "replies": 5},
        ]
        for index, values in enumerate(samples, 2):
            post = self.post("p" + str(index), str(300 + index), content_type="tool_review")
            self.store.snapshot(
                post["id"], "csv", NOW, NOW - timedelta(hours=5), values, x_id=post["x_id"]
            )
        report = analyse(self.store, ACCOUNT, NOW, provider="csv")
        group = report["content_types"][0]
        self.assertEqual(group["sample_count"], 3)
        self.assertEqual(group["growth_comparable_count"], 2)
        self.assertEqual(group["total_impressions"], 60000)
        self.assertEqual(group["per_1000"]["replies"], 0.25)
        self.assertEqual(group["per_1000"]["profile_clicks"], 0.2)
        self.assertEqual(group["per_1000"]["attributed_follows"], 0.1)
        self.assertEqual(group["metric_impressions"]["attributed_follows"], 10000)
        self.assertEqual(group["metric_coverage"]["attributed_follows"],
                         {"known_posts": 2, "eligible_posts": 3, "fraction": 0.6667})
        self.assertEqual(report["growth_comparable_posts"], 2)
        self.assertEqual(report["ranking_metric"], "replies")
        self.assertEqual(report["rankings"][0]["post_id"], "p1")
        self.assertIsNone(next(row for row in report["rankings"] if row["post_id"] == "p3")
                          ["per_1000"]["attributed_follows"])

    def test_zero_impressions_do_not_make_conversion_rates_or_complete_samples(self):
        self.snap(impressions=0, replies=3, profile_clicks=0, attributed_follows=0)
        report = analyse(self.store, ACCOUNT, NOW, provider="csv")
        self.assertEqual(report["growth_comparable_posts"], 0)
        self.assertEqual(report["content_types"][0]["total_impressions"], 0)
        self.assertIsNone(report["rankings"][0]["per_1000"]["attributed_follows"])
        self.assertEqual(report["rankings"][0]["metrics"]["attributed_follows"], 0)

    def test_snapshot_selection_is_not_latest_lifetime_rank(self):
        self.post("p2", "2111000000000000002", hours=200)
        self.store.snapshot(
            "p2", "csv", NOW, NOW, {"likes": 1000, "impressions": 2000}, x_id="2111000000000000002"
        )
        self.assertEqual(
            analyse(self.store, ACCOUNT, NOW, provider="csv", age_hours=24)["measured_posts"], 0
        )

    def test_identity_binding_idempotent_not_quote_source(self):
        self.post("p2", None, identity_basis="unresolved")
        self.store.bind_identity("p2", ACCOUNT, "2111000000000000002", "buffer_receipt")
        self.store.bind_identity("p2", ACCOUNT, "2111000000000000002", "buffer_receipt")
        with self.assertRaises(AnalyticsError):
            self.store.bind_identity("p2", ACCOUNT, "2111000000000000003", "buffer_receipt")

    def test_second_connection_deduplication(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "a.db"
            a = Store.local(p)
            a.install_local()
            b = Store.local(p)
            try:
                data = dict(
                    local_id="p",
                    account_id=ACCOUNT,
                    text="一个真实来源的简短说明",
                    published_at=NOW - timedelta(hours=30),
                    x_id="123",
                    identity_basis="owner_csv",
                    now=NOW,
                )
                a.register(**data)
                self.assertFalse(b.register(**data))
                a.checkpoints("p", "buffer")
                row = a.plan(ACCOUNT, "buffer", NOW)["due"][0]
                a.reserve_checkpoint(row, NOW, max_calls=1, max_reserved_usd=0, call_reserve_usd=0)
                with self.assertRaises(AnalyticsError):
                    b.reserve_checkpoint(
                        row, NOW, max_calls=1, max_reserved_usd=0, call_reserve_usd=0
                    )
            finally:
                a.conn.close()
                b.conn.close()


if __name__ == "__main__":
    unittest.main()
