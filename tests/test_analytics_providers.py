import copy
import unittest
from datetime import timedelta

from xautoposter.analytics import AnalyticsError, Store, dated, digest
from xautoposter.analytics_providers import BufferInsights, Options, XOfficial, sync
from xautoposter.buffer import Buffer
from xautoposter.database import Database
from xautoposter.transport import RemoteError

NOW = dated("2026-10-18T00:00:00Z")
ACCOUNT = "1234567890123456789"
XID = "2111000000000000001"


class HTTP:
    def __init__(self, response=None, error=None):
        self.response, self.error, self.calls = response, error, []

    def json(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.error:
            raise self.error
        return copy.deepcopy(self.response), {}


class ProviderTests(unittest.TestCase):
    def setUp(self):
        self.store = Store.local(":memory:")
        self.store.install_local()
        self.addCleanup(self.store.conn.close)
        self.db = Database("sqlite:///:memory:", initialize=True)
        self.addCleanup(self.db.close)
        self.store.register(
            local_id="p",
            account_id=ACCOUNT,
            x_id=XID,
            identity_basis="owner_csv",
            text="具体的工具变化",
            buffer_id="buffer-post",
            published_at=NOW - timedelta(hours=30),
            now=NOW,
        )
        self.store.checkpoints("p", "buffer")
        self.store.checkpoints("p", "x_official")
        self.cfg = {
            "buffer": {
                "daily_request_budget": 90,
                "monthly_request_budget": 2500,
                "quarter_hour_request_budget": 90,
            }
        }
        self.raw = {
            "data": {
                "post": {
                    "id": "buffer-post",
                    "text": "具体的工具变化",
                    "channelId": "channel",
                    "status": "sent",
                    "externalLink": "https://x.com/owner/status/" + XID,
                    "sentAt": "2026-10-16T18:00:00Z",
                    "metricsUpdatedAt": "2026-10-17T19:00:00Z",
                    "metrics": [
                        {"type": "impressions", "value": 1000, "unit": "count"},
                        {"type": "reactions", "value": 15, "unit": "count"},
                        {"type": "comments", "value": 2, "unit": "count"},
                        {"type": "reposts", "value": 3, "unit": "count"},
                    ],
                }
            }
        }
        self.http = HTTP(self.raw)
        self.buffer = Buffer(
            "test-credential-never-printed", "organization", "channel", self.http, self.db, self.cfg
        )
        self.provider = BufferInsights(self.buffer, personal_insights_approved=True)
        self.options = Options(
            enabled=True, approval_ref="owner-approved-single-test", daily_calls=2
        )

    def test_default_off_without_network(self):
        with self.assertRaises(AnalyticsError):
            sync(self.store, ACCOUNT, self.provider, Options(), NOW)
        self.assertFalse(self.http.calls)

    def test_one_official_query_and_reuse_global_budget(self):
        r = sync(self.store, ACCOUNT, self.provider, self.options, NOW)
        self.assertEqual(r["completed"], 1)
        self.assertEqual(len(self.http.calls), 1)
        self.assertEqual(self.db.api_total("buffer", NOW - timedelta(days=1))["calls"], 1)
        query = self.http.calls[0][1]["payload"]["query"]
        self.assertNotIn("mutation", query)
        self.assertIn("metricsUpdatedAt", query)
        r = sync(self.store, ACCOUNT, self.provider, self.options, NOW)
        self.assertEqual(r["attempted"], 0)
        self.assertEqual(len(self.http.calls), 1)

    def test_buffer_unsupported_metrics_stay_unknown(self):
        self.raw["data"]["post"]["metrics"] += [
            {"type": "views", "value": 999, "unit": "count"},
            {"type": "follows", "value": 9, "unit": "count"},
            {"type": "quotes", "value": 7, "unit": "count"},
        ]
        self.http.response = self.raw
        r = self.provider.fetch(self.store.post("p"), NOW)
        self.assertEqual(r["metrics"]["impressions"], 1000)
        for k in ["bookmarks", "quotes", "attributed_follows", "profile_clicks"]:
            self.assertIsNone(r["metrics"][k])

    def test_missing_metrics_one_attempt_per_utc_day(self):
        self.http.response["data"]["post"]["metrics"] = []
        self.assertEqual(
            sync(self.store, ACCOUNT, self.provider, self.options, NOW)["missing_metrics"], 1
        )
        self.assertEqual(
            sync(self.store, ACCOUNT, self.provider, self.options, NOW)["attempted"], 0
        )
        self.assertEqual(len(self.http.calls), 1)

    def test_shared_budget_headroom_blocks_before_http(self):
        for _ in range(80):
            self.db.reserve_api("buffer", "query", "", 0, NOW)
        r = sync(self.store, ACCOUNT, self.provider, self.options, NOW)
        self.assertEqual(r["stopped"], "existing_budget_or_cooldown")
        self.assertFalse(self.http.calls)

    def test_existing_provider_cooldown_blocks(self):
        self.db.defer("buffer", NOW, 3600)
        self.assertEqual(
            sync(self.store, ACCOUNT, self.provider, self.options, NOW)["stopped"],
            "existing_budget_or_cooldown",
        )
        self.assertFalse(self.http.calls)

    def test_auth_rate_and_unknown_stop_no_retry(self):
        for status, expected in [
            (401, "auth_failed"),
            (403, "permission_denied"),
            (429, "rate_limited"),
            (502, "unknown"),
            (0, "unknown"),
        ]:
            with self.subTest(status=status):
                self.setUp()
                self.http.error = RemoteError(
                    "sensitive provider details must never escape", status, 120
                )
                r = sync(self.store, ACCOUNT, self.provider, self.options, NOW)
                self.assertEqual(r["stopped"], expected)
                self.assertEqual(len(self.http.calls), 1)
                with self.assertRaises(AnalyticsError):
                    sync(self.store, ACCOUNT, self.provider, self.options, NOW)
                self.assertEqual(len(self.http.calls), 1)

    def test_wrong_identity_never_stores_snapshot(self):
        for field, value in [
            ("channelId", "wrong"),
            ("text", "changed"),
            ("externalLink", "https://x.com/owner/status/999"),
            ("sentAt", "2026-10-16T19:00:00Z"),
        ]:
            with self.subTest(field=field):
                self.setUp()
                self.http.response["data"]["post"][field] = value
                r = sync(self.store, ACCOUNT, self.provider, self.options, NOW)
                self.assertEqual(r["stopped"], "identity_or_metrics_invalid")
                self.assertFalse(self.store.rows("SELECT * FROM analytics_snapshots"))

    def test_numeric_and_duplicate_metrics_rejected(self):
        self.http.response["data"]["post"]["metrics"].append(
            {"type": "reactions", "value": 15, "unit": "count"}
        )
        with self.assertRaises(AnalyticsError):
            self.provider.fetch(self.store.post("p"), NOW)

    def test_personal_insights_not_assumed_from_posting(self):
        p = BufferInsights(self.buffer)
        with self.assertRaises(AnalyticsError):
            p.fetch(self.store.post("p"), NOW)
        self.assertFalse(self.http.calls)

    def test_unresolved_id_is_bound_from_actual_receipt(self):
        self.store.execute(
            "UPDATE analytics_posts SET x_id=NULL,identity_basis='unresolved' WHERE id='p'"
        )
        r = sync(self.store, ACCOUNT, self.provider, self.options, NOW)
        self.assertEqual(r["completed"], 1)
        self.assertEqual(self.store.post("p")["x_id"], XID)
        self.assertEqual(self.store.post("p")["identity_basis"], "buffer_receipt")

    def x_provider(self, raw=None, **kwargs):
        raw = raw or {
            "data": {
                "id": XID,
                "author_id": ACCOUNT,
                "created_at": "2026-10-16T18:00:00Z",
                "text": "具体的工具变化",
                "public_metrics": {
                    "impression_count": 100,
                    "like_count": 2,
                    "reply_count": 0,
                    "retweet_count": 1,
                    "quote_count": 0,
                    "bookmark_count": 1,
                },
            }
        }
        http = HTTP(raw)
        p = XOfficial(
            "official-oauth-token-fixture",
            http,
            self.db,
            account_id=ACCOUNT,
            approved=True,
            per_call_reserved_usd=0.005,
            daily_calls=2,
            daily_reserved_usd=0.01,
            **kwargs,
        )
        return p, http

    def test_official_x_read_only_and_cost_preserved(self):
        p, http = self.x_provider()
        r = p.fetch(self.store.post("p"), NOW)
        self.assertEqual(r["metrics"]["bookmarks"], 1)
        self.assertIsNone(r["metrics"]["profile_clicks"])
        self.assertTrue(http.calls[0][0].startswith("https://api.x.com/2/tweets/"))
        self.assertFalse(http.calls[0][1]["safe_read"])
        self.assertNotIn("payload", http.calls[0][1])
        self.assertEqual(self.db.api_total("x_metrics", NOW - timedelta(days=1))["cost"], 0.005)

    def test_official_x_expands_only_exact_same_response_link(self):
        p, http = self.x_provider()
        text = "工具更新的说明\nhttps://example.com/source?q=1#detail"
        post = {**self.store.post("p"), "text_hash": digest(text)}
        http.response["data"].update(
            text="工具更新的说明\nhttps://t.co/Abc123",
            entities={
                "urls": [
                    {
                        "url": "https://t.co/Abc123",
                        "expanded_url": "https://example.com/source?q=1#detail",
                        "unwound_url": "https://untrusted.example/ignored",
                    }
                ]
            },
        )
        self.assertEqual(p.fetch(post, NOW)["metrics"]["likes"], 2)
        self.assertEqual(len(http.calls), 1)
        self.assertIn("entities,note_tweet", http.calls[0][0])

    def test_official_x_long_post_uses_full_note_with_own_entities(self):
        p, http = self.x_provider()
        opening = "完整长帖的具体解释。" * 40
        text = opening + "\nhttps://example.com/primary"
        post = {**self.store.post("p"), "text_hash": digest(text)}
        http.response["data"].update(
            text="完整长帖的具体解释…… https://t.co/Preview",
            note_tweet={
                "text": opening + "\nhttps://t.co/Full123",
                "entities": {
                    "urls": [
                        {
                            "url": "https://t.co/Full123",
                            "expanded_url": "https://example.com/primary",
                        }
                    ]
                },
            },
        )
        self.assertEqual(p.fetch(post, NOW)["metrics"]["likes"], 2)
        self.assertEqual(len(http.calls), 1)

    def test_official_x_note_preview_cannot_validate_incomplete_text(self):
        p, http = self.x_provider()
        http.response["data"]["note_tweet"] = {"text": "具体的工具变化，以及不能忽略的附加条件。"}
        with self.assertRaisesRegex(AnalyticsError, "identity_mismatch"):
            p.fetch(self.store.post("p"), NOW)

    def test_official_x_raw_complete_text_and_null_note_are_supported(self):
        p, http = self.x_provider()
        http.response["data"]["note_tweet"] = None
        self.assertEqual(p.fetch(self.store.post("p"), NOW)["metrics"]["likes"], 2)

    def test_official_x_wrong_or_ambiguous_expansion_stops(self):
        for rows in [
            [{"url": "https://t.co/Abc123", "expanded_url": "https://example.com/wrong"}],
            [
                {"url": "https://t.co/Abc123", "expanded_url": "https://example.com/source"},
                {"url": "https://t.co/Abc123", "expanded_url": "https://example.com/wrong"},
            ],
            [{"url": "https://t.co/Abc123", "expanded_url": "javascript:alert(1)"}],
            [
                {
                    "url": "https://t.co/Abc123",
                    "expanded_url": "https://user:pass@example.com/source",
                }
            ],
        ]:
            with self.subTest(rows=rows):
                self.setUp()
                p, http = self.x_provider()
                http.response["data"].update(
                    text="来源 https://t.co/Abc123", entities={"urls": rows}
                )
                post = {
                    **self.store.post("p"),
                    "text_hash": digest("来源 https://example.com/source"),
                }
                with self.assertRaisesRegex(AnalyticsError, "identity_mismatch"):
                    p.fetch(post, NOW)
                self.assertEqual(len(http.calls), 1)

    def test_official_x_partial_url_token_is_never_replaced(self):
        p, http = self.x_provider()
        http.response["data"].update(
            text="来源 https://t.co/Abc123?extra=1",
            entities={
                "urls": [
                    {"url": "https://t.co/Abc123", "expanded_url": "https://example.com/source"}
                ]
            },
        )
        post = {
            **self.store.post("p"),
            "text_hash": digest("来源 https://example.com/source?extra=1"),
        }
        with self.assertRaisesRegex(AnalyticsError, "identity_mismatch"):
            p.fetch(post, NOW)

    def test_official_x_extra_media_link_is_not_removed_to_force_match(self):
        p, http = self.x_provider()
        http.response["data"].update(
            text="具体的工具变化 https://t.co/Media123",
            entities={
                "urls": [
                    {
                        "url": "https://t.co/Media123",
                        "expanded_url": "https://x.com/owner/status/2111000000000000001/photo/1",
                    }
                ]
            },
        )
        with self.assertRaisesRegex(AnalyticsError, "identity_mismatch"):
            p.fetch(self.store.post("p"), NOW)

    def test_official_x_note_does_not_borrow_unrelated_root_entities(self):
        p, http = self.x_provider()
        http.response["data"].update(
            entities={
                "urls": [
                    {"url": "https://t.co/Abc123", "expanded_url": "https://example.com/source"}
                ]
            },
            note_tweet={"text": "完整正文 https://t.co/Abc123"},
        )
        post = {
            **self.store.post("p"),
            "text_hash": digest("完整正文 https://example.com/source"),
        }
        with self.assertRaisesRegex(AnalyticsError, "identity_mismatch"):
            p.fetch(post, NOW)

    def test_official_x_reservation_mismatch_stops_before_network(self):
        provider, http = self.x_provider()
        with self.assertRaisesRegex(AnalyticsError, "reservation_mismatch"):
            sync(
                self.store,
                ACCOUNT,
                provider,
                Options(
                    enabled=True,
                    approval_ref="owner",
                    provider="x_official",
                    daily_calls=2,
                    daily_reserved_usd=0.01,
                    per_call_reserved_usd=0.001,
                ),
                NOW,
            )
        self.assertFalse(http.calls)
        self.assertFalse(self.store.rows("SELECT * FROM analytics_operations"))

    def test_publishing_headroom_rechecked_atomically(self):
        from xautoposter.ai import BudgetExceeded
        from xautoposter.analytics_providers import PublishingHeadroomLedger

        for _ in range(80):
            self.db.reserve_api("buffer", "query", "", 0, NOW)
        ledger = PublishingHeadroomLedger(self.db, 10)
        with self.assertRaises(BudgetExceeded):
            ledger.guarded_reserve(
                "buffer", "query", "", 0, NOW, [(NOW - timedelta(days=1), 90, "calls")]
            )
        self.assertEqual(self.db.api_total("buffer", NOW - timedelta(days=1))["calls"], 80)

    def test_official_x_wrong_author_rejected(self):
        p, http = self.x_provider()
        http.response["data"]["author_id"] = "999"
        with self.assertRaises(AnalyticsError):
            p.fetch(self.store.post("p"), NOW)

    def test_private_metrics_only_explicit_approval(self):
        p, http = self.x_provider(private_metrics_approved=True)
        http.response["data"]["non_public_metrics"] = {"user_profile_clicks": 5}
        self.assertEqual(p.fetch(self.store.post("p"), NOW)["metrics"]["profile_clicks"], 5)
        self.assertIn("non_public_metrics", http.calls[0][0])

    def test_invalid_options(self):
        for opts in [
            Options(daily_calls=-1),
            Options(enabled=True),
            Options(enabled=True, approval_ref="ok", provider="x_official"),
            Options(buffer_headroom=0),
            Options(daily_reserved_usd=float("nan")),
        ]:
            with self.subTest(opts=opts), self.assertRaises(AnalyticsError):
                opts.validate()


if __name__ == "__main__":
    unittest.main()
