"""Offline millisecond Buffer receipts against the publisher's second precision."""

import copy
from datetime import timedelta
import json
import unittest

import test_analytics_bootstrap as fixtures
from xautoposter.analytics import AnalyticsError, dated, stamp
from xautoposter.analytics_providers import BUFFER_QUERY, BufferInsights
from xautoposter.buffer import Buffer
from xautoposter.delivery_receipts import make_receipt, read_receipt
from xautoposter.util import iso


class ReceiptPrecisionTests(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.BootstrapTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.db, self.cfg, self.store = fixture.db, fixture.cfg, fixture.store
        self.now = dated("2026-10-19T00:30:00Z")
        self.published = dated("2026-10-18T21:14:01Z")
        self.db.update_post("local-post", self.now, published_at=iso(self.published))
        self.store.execute("UPDATE analytics_posts SET published_at=?,x_id=? WHERE id=?",
                           (stamp(self.published), fixtures.XID, "local-post"))
        self.row = self.db.one("SELECT * FROM posts WHERE id='local-post'")
        self.remote = {**copy.deepcopy(fixture.post),
                       "sentAt": "2026-10-18T21:14:01.025Z",
                       "metricsUpdatedAt": "2026-10-19T00:00:00Z",
                       "metrics": [{"type": "impressions", "value": 1000, "unit": "count"}]}
        self.analytics_post = self.store.post("local-post")
        self.analytics_post["sources_json"] = json.dumps({
            "urls": ["https://x.com/source/status/" + fixtures.QUOTE_ID],
            "publication": {"format": "native_quote", "quote_id": fixtures.QUOTE_ID},
        })
        self.calls = 0
        outer = self

        class FixtureHTTP:
            def json(self, url, **kwargs):
                outer.calls += 1
                outer.assertEqual(url, "https://api.buffer.com")
                outer.assertEqual(kwargs["payload"]["query"], BUFFER_QUERY)
                outer.assertNotIn("mutation", kwargs["payload"]["query"].lower())
                return {"data": {"post": copy.deepcopy(outer.remote)}}, {}

        self.client = Buffer("offline-fixture", "organization-fixture", "channel-fixture",
                             FixtureHTTP(), self.db, self.cfg)
        self.provider = BufferInsights(self.client, personal_insights_approved=True)

    def receipt(self, *, now=None):
        return make_receipt(self.row, self.remote, channel_id=self.client.channel,
                            account_id=fixtures.ACCOUNT, now=now or self.now)

    def assert_rejected(self, *, now=None):
        self.assertIsNone(self.receipt(now=now))
        with self.assertRaises(AnalyticsError):
            self.provider.fetch(self.analytics_post, now or self.now)

    def test_millisecond_provider_receipt_matches_canonical_publisher_second(self):
        receipt = self.receipt()
        self.assertEqual(receipt["published_at"], "2026-10-18T21:14:01+00:00")
        self.assertEqual(receipt["x_id"], fixtures.XID)
        self.assertEqual(self.provider.fetch(self.analytics_post, self.now)["metrics"]["impressions"], 1000)
        self.assertEqual(self.calls, 1)

    def test_actual_receipt_storage_round_trip_preserves_identity_and_canonical_time(self):
        self.assertTrue(self.db.record_published_receipt(
            "local-post", self.remote, self.now,
            channel_id=self.client.channel, account_id=fixtures.ACCOUNT))
        saved = self.db.one("SELECT * FROM posts WHERE id='local-post'")
        receipt = read_receipt(saved, fixtures.ACCOUNT, now=self.now)
        self.assertIsNotNone(receipt)
        self.assertEqual(receipt, self.receipt())
        for key in ("published_at", "buffer_id", "text", "text_hash"):
            self.assertEqual(saved[key], self.row[key])

    def test_same_canonical_second_accepts_milliseconds_microseconds_and_timezone(self):
        for value in ("2026-10-18T21:14:01.001Z", "2026-10-18T21:14:01.999999Z",
                      "2026-10-19T05:14:01.025+08:00"):
            with self.subTest(value=value):
                self.remote["sentAt"] = value
                self.assertIsNotNone(self.receipt())
                self.assertEqual(self.provider.fetch(self.analytics_post, self.now)["x_id"], fixtures.XID)

    def test_adjacent_seconds_are_rejected_even_when_only_one_millisecond_apart(self):
        for value in ("2026-10-18T21:14:00.999Z", "2026-10-18T21:14:02.000Z"):
            with self.subTest(value=value):
                self.remote["sentAt"] = value
                self.assert_rejected()

    def test_future_millisecond_in_same_second_is_not_rounded_into_the_present(self):
        self.remote["sentAt"] = "2026-10-18T21:14:01.101Z"
        self.assert_rejected(now=self.published + timedelta(milliseconds=100))

    def test_stored_future_time_is_not_hidden_by_same_second_normalization(self):
        self.row["published_at"] = "2026-10-18T21:14:01.200Z"
        self.analytics_post["published_at"] = self.row["published_at"]
        self.remote["sentAt"] = "2026-10-18T21:14:01.099Z"
        self.assert_rejected(now=self.published + timedelta(milliseconds=100))

    def test_different_post_channel_text_status_or_quote_remains_rejected(self):
        original = copy.deepcopy(self.remote)
        changes = ({"id": "other-buffer-post"}, {"channelId": "other-channel"},
                   {"text": original["text"] + " changed"}, {"status": "scheduled"},
                   {"metadata": {"__typename": "TwitterPostMetadata", "retweet":
                                 {"id": fixtures.XID}}})
        for change in changes:
            with self.subTest(change=change):
                self.remote = {**original, **change}
                self.assert_rejected()

    def test_source_quote_identity_is_not_accepted_as_own_identity(self):
        self.remote["externalLink"] = "https://x.com/source/status/" + fixtures.QUOTE_ID
        self.analytics_post["x_id"] = None  # Unbound identities still need source exclusion.
        self.assert_rejected()

    def test_non_quote_source_identity_is_also_excluded(self):
        source_id = "2111000000000000099"
        source_url = "https://x.com/source/status/" + source_id
        evidence = json.loads(self.row["evidence_json"])
        evidence["news"].append({"id": "other-source", "url": source_url})
        self.row["evidence_json"] = json.dumps(evidence)
        metadata = json.loads(self.analytics_post["sources_json"])
        metadata["urls"].append(source_url)
        self.analytics_post["sources_json"] = json.dumps(metadata)
        self.analytics_post["x_id"] = None
        self.remote["externalLink"] = source_url
        self.assert_rejected()

    def test_different_numeric_account_still_cannot_create_receipt(self):
        self.remote["externalLink"] = f"https://x.com/{fixtures.ACCOUNT}/status/{fixtures.XID}"
        self.assertIsNotNone(self.receipt())
        self.remote["externalLink"] = f"https://x.com/{fixtures.OTHER}/status/{fixtures.XID}"
        self.assertIsNone(self.receipt())

    def test_saved_cross_second_or_future_observation_is_not_accepted(self):
        receipt = self.receipt()
        evidence = json.loads(self.row["evidence_json"])
        for change in ({"published_at": "2026-10-18T21:14:02+00:00"},
                       {"observed_at": iso(self.now + timedelta(seconds=1))}):
            with self.subTest(change=change):
                evidence["delivery_receipt"] = {**receipt, **change}
                row = {**self.row, "evidence_json": json.dumps(evidence)}
                self.assertIsNone(read_receipt(row, fixtures.ACCOUNT, now=self.now))


if __name__ == "__main__":
    unittest.main()
