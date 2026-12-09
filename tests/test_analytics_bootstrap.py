"""Identity bootstrap against fixture Buffer responses and existing SQLite ledgers."""

import copy
from contextlib import redirect_stdout
from datetime import timedelta
import io
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from xautoposter import analytics_bootstrap as BOOT
from xautoposter.adaptive_runtime import PublisherAnalyticsStore
from xautoposter.analytics import dated, digest, stamp
from xautoposter.config import load
from xautoposter.database import Database
from xautoposter.publication import pin_publication, publication_for
from xautoposter.transport import RemoteError
from xautoposter.util import normalize


NOW = dated("2026-10-18T06:00:00Z")
ACCOUNT = "1234567890123456789"
OTHER = "1234567890123456790"
XID = "2111000000000000001"
QUOTE_ID = "2110000000000000001"
KEY = "buffer-private-fixture-credential"


class FixtureHTTP:
    def __init__(self, channel, post):
        self.channel, self.post, self.calls = channel, post, []
        self.error, self.on_post, self.headers = None, None, {}

    def json(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.error:
            raise self.error
        query = kwargs["payload"]["query"]
        if query == BOOT.CHANNEL_QUERY:
            value = {"channel": self.channel}
        elif query == BOOT.POST_QUERY:
            if self.on_post:
                self.on_post()
            value = {"post": self.post}
        else:
            raise AssertionError("Unexpected fixture query")
        return {"data": copy.deepcopy(value)}, self.headers


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        self.cfg = load()
        self.env = {"BUFFER_API_KEY": KEY, "BUFFER_ORGANIZATION_ID": "organization-fixture",
                    "BUFFER_CHANNEL_ID": "channel-fixture"}
        self.db = Database("sqlite:///:memory:", initialize=True)
        self.addCleanup(self.db.close)
        self.store = PublisherAnalyticsStore(self.db)
        self.store.install_local()  # Fixture setup only; the utility never installs a schema.
        self.channel = {"id": "channel-fixture", "organizationId": "organization-fixture",
                        "service": "twitter", "serviceId": ACCOUNT, "name": "真实身份测试频道",
                        "isDisconnected": False, "isLocked": False}
        self.seed()

    def seed(self, *, native=True, pinned=True):
        url = "https://x.com/source/status/" + QUOTE_ID if native else "https://example.com/source"
        text = "这个具体变化需要结合原文理解。\n" + url
        evidence = {"news": [{"id": "source", "url": url}],
                    "claims": [{"source_id": "source", "statement": "Source statement",
                                "quote": "Source statement"}]}
        post = {"id": "local-post", "topic_id": "topic", "topic_label": "Fixture",
                "text": text, "text_hash": digest(normalize(text)), "evidence_json": json.dumps(evidence),
                "quality_score": 90, "value_score": 90, "generated_at": stamp(NOW - timedelta(hours=73)),
                "expires_at": stamp(NOW - timedelta(hours=50)), "status": "ready", "run_id": "fixture",
                "updated_at": stamp(NOW), "news_ids": []}
        if pinned:
            post = pin_publication(post)
        self.db.add_post(post, NOW)
        self.db.update_post(post["id"], NOW, status="published", buffer_id="buffer-post",
                            published_at=stamp(NOW - timedelta(hours=72)))
        row = self.db.one("SELECT * FROM posts WHERE id='local-post'")
        wire = publication_for(row, legacy_if_unpinned=True)
        self.store.register(local_id=row["id"], account_id=ACCOUNT, buffer_id=row["buffer_id"],
                            text=wire["text"], published_at=row["published_at"], now=NOW)
        quote = {"id": QUOTE_ID, "url": url} if wire["quote_id"] else None
        self.post = {"id": "buffer-post", "text": wire["text"], "channelId": "channel-fixture",
                     "status": "sent", "externalLink": "https://x.com/owner/status/" + XID,
                     "sentAt": row["published_at"],
                     "metadata": {"__typename": "TwitterPostMetadata", "retweet": quote}}
        self.http = FixtureHTTP(self.channel, self.post)

    def run_check(self, command="post", **kwargs):
        options = {"execute": True, "publisher": self.db, "http": self.http,
                   "environ": self.env, "clock": lambda: NOW}
        if command == "post":
            options.update(account=ACCOUNT, post_id="local-post")
        options.update(kwargs)
        return BOOT.run(self.cfg, command, **options)

    def assert_unbound(self):
        self.assertIsNone(self.store.post("local-post")["x_id"])
        self.assertEqual(self.store.rows("SELECT * FROM analytics_snapshots"), [])
        self.assertEqual(self.store.rows("SELECT * FROM analytics_operations"), [])
        self.assertEqual(self.store.rows("SELECT * FROM analytics_checkpoints"), [])

    def test_preview_never_reads_config_environment_database_or_transport(self):
        with (patch.object(BOOT, "load", side_effect=AssertionError("config read")),
              patch.object(BOOT, "Database", side_effect=AssertionError("database")),
              patch.object(BOOT, "HTTP", side_effect=AssertionError("transport")),
              patch.object(BOOT, "os", SimpleNamespace(environ=None))):
            for args in (["--config", "/nonexistent", "account"],
                         ["post", "--account", ACCOUNT, "--post-id", "local-post"]):
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(BOOT.main(args), 0)
                result = json.loads(output.getvalue())
                self.assertEqual(result["status"], "preview")
                self.assertEqual(result["buffer_requests"], 0)
                self.assertFalse(result["buffer_ledger_may_have_changed"])

    def test_invalid_apply_flags_fail_before_configuration_or_credentials(self):
        with patch.object(BOOT, "load", side_effect=AssertionError("config read")):
            for args in (["account", "--apply"],
                         ["post", "--account", ACCOUNT, "--post-id", "local-post", "--apply"]):
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(BOOT.main(args), 1)
                self.assertEqual(json.loads(output.getvalue())["buffer_requests"], 0)
        self.assertEqual(self.run_check("account", apply=True)["status"], "blocked")
        self.assertEqual(self.http.calls, [])

    def test_account_is_one_exact_channel_read_and_works_without_analytics(self):
        fresh = Database("sqlite:///:memory:", initialize=True)
        self.addCleanup(fresh.close)
        before = fresh.conn.total_changes
        with patch.object(BOOT, "PublisherAnalyticsStore", side_effect=AssertionError("analytics dependency")):
            result = self.run_check("account", publisher=fresh)
        self.assertEqual(result["status"], "verified", result)
        self.assertEqual(result["account_id"], ACCOUNT)
        self.assertEqual(result["channel_name"], self.channel["name"])
        self.assertEqual(result["buffer_requests"], 1)
        self.assertTrue(result["buffer_ledger_may_have_changed"])
        self.assertEqual(fresh.conn.total_changes, before + 1)
        self.assertEqual(self.http.calls[0][1]["payload"]["variables"], {"input": {"id": "channel-fixture"}})
        query = self.http.calls[0][1]["payload"]["query"]
        self.assertNotIn("metrics", query)
        self.assertNotIn("mutation", query)
        self.assertNotIn(KEY, json.dumps(result))

    def test_all_configured_accounts_must_agree_before_any_database_or_request(self):
        self.cfg["adaptive_content"]["account_id"] = ACCOUNT
        for env_account, explicit in ((OTHER, None), (ACCOUNT, OTHER)):
            with self.subTest(env_account=env_account, explicit=explicit):
                self.env["ANALYTICS_ACCOUNT_ID"] = env_account
                with patch.object(self.db, "one", side_effect=AssertionError("database read")):
                    result = self.run_check("account", account=explicit)
                self.assertEqual(result["reason"], "configured_account_mismatch")
                self.assertEqual(result["buffer_requests"], 0)
        self.assertEqual(self.http.calls, [])

    def test_expected_account_can_be_supplied_to_account_command(self):
        result = self.run_check("account", account=OTHER)
        self.assertEqual(result["reason"], "buffer_account_mismatch")
        self.assertEqual(result["buffer_requests"], 1)

    def test_channel_identity_flags_and_owner_identifier_fail_closed(self):
        original = copy.deepcopy(self.channel)
        for changes in ({"id": "other"}, {"organizationId": "other"}, {"service": "facebook"},
                        {"isDisconnected": True}, {"isLocked": True}, {"isLocked": "false"},
                        {"serviceId": "@handle"}, {"serviceId": "twitter:" + ACCOUNT},
                        {"serviceId": 123}, {"serviceId": None}, {"serviceId": OTHER},
                        {"name": KEY}, {"name": "bad\nname"}):
            with self.subTest(changes=changes):
                self.http.channel = {**original, **changes}
                result = self.run_check(apply=True)
                self.assertEqual(result["status"], "blocked")
                self.assertEqual(result["buffer_requests"], 1)
                self.assertNotIn(KEY, json.dumps(result))
                self.assert_unbound()

    def test_post_verification_has_exactly_two_queries_and_no_binding_without_apply(self):
        before = self.db.conn.total_changes
        result = self.run_check()
        self.assertEqual(result["status"], "verified", result)
        self.assertEqual(result["x_id"], XID)
        self.assertTrue(result["native_quote"])
        self.assertEqual(result["buffer_requests"], 2)
        self.assertEqual(self.db.conn.total_changes, before + 2)
        self.assertEqual([call[1]["payload"]["variables"] for call in self.http.calls],
                         [{"input": {"id": "channel-fixture"}}, {"input": {"id": "buffer-post"}}])
        self.assert_unbound()
        for secret in (KEY, self.post["text"], "Source statement"):
            self.assertNotIn(secret, json.dumps(result, ensure_ascii=False))

    def test_apply_binds_once_and_preserves_every_other_ledger_field(self):
        before = self.store.post("local-post")
        published = self.db.one("SELECT * FROM posts WHERE id='local-post'")
        result = self.run_check(apply=True)
        self.assertEqual(result["status"], "bound", result)
        self.assertTrue(result["applied"])
        after = self.store.post("local-post")
        self.assertEqual(after, {**before, "x_id": XID, "identity_basis": "buffer_receipt"})
        again = self.run_check(apply=True)
        self.assertEqual(again["status"], "already_bound", again)
        self.assertFalse(again["applied"])
        self.assertEqual(self.store.post("local-post"), after)
        self.assertEqual(self.db.one("SELECT * FROM posts WHERE id='local-post'"), published)
        self.assertEqual(len(self.store.rows("SELECT * FROM analytics_posts")), 1)
        self.assertEqual(self.store.rows("SELECT * FROM analytics_checkpoints"), [])

    def test_unknown_or_unpublished_post_never_reads_buffer(self):
        for status in ("ready", "queued", "sending", "uncertain", "failed", "cancelled"):
            with self.subTest(status=status):
                self.db.execute("UPDATE posts SET status=? WHERE id='local-post'", (status,))
                result = self.run_check(apply=True)
                self.assertEqual(result["reason"], "known_published_post_required")
                self.assertEqual(result["buffer_requests"], 0)
        self.assertEqual(self.http.calls, [])

    def test_missing_registration_is_not_implicitly_inventoried(self):
        self.store.execute("DELETE FROM analytics_posts")
        result = self.run_check(apply=True)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["buffer_requests"], 0)
        self.assertEqual(self.store.rows("SELECT * FROM analytics_posts"), [])
        self.assertFalse(self.db.rows("SELECT * FROM api_usage"))

    def test_registered_immutable_fields_must_match_before_buffer(self):
        original = self.store.post("local-post")
        for column, value in (("account_id", OTHER), ("buffer_id", "wrong"), ("text", "other text"),
                              ("text_hash", "0" * 64), ("published_at", stamp(NOW - timedelta(hours=71)))):
            with self.subTest(column=column):
                self.store.execute(f"UPDATE analytics_posts SET {column}=? WHERE id='local-post'", (value,))
                result = self.run_check(apply=True)
                self.assertEqual(result["reason"], "registered_publication_mismatch")
                self.assertEqual(result["buffer_requests"], 0)
                self.store.execute(f"UPDATE analytics_posts SET {column}=? WHERE id='local-post'", (original[column],))
        self.assert_unbound()

    def test_remote_post_identity_text_time_and_native_quote_must_match(self):
        original = copy.deepcopy(self.post)
        for changes in ({"id": "wrong"}, {"channelId": "wrong"}, {"status": "scheduled"},
                        {"text": original["text"] + " changed"},
                        {"sentAt": stamp(NOW - timedelta(hours=72) + timedelta(microseconds=1))},
                        {"metadata": None},
                        {"metadata": {"__typename": "TwitterPostMetadata", "retweet": {"id": XID, "url": original["externalLink"]}}},
                        {"externalLink": "https://x.com/source/status/" + QUOTE_ID},
                        {"externalLink": "https://x.com/owner/status/" + XID + "?token=private"}):
            with self.subTest(changes=changes):
                self.http.post = {**original, **changes}
                result = self.run_check(apply=True)
                self.assertEqual(result["status"], "blocked")
                self.assertEqual(result["buffer_requests"], 2)
                self.assert_unbound()

    def test_existing_binding_conflict_never_overwrites_identity(self):
        self.store.bind_identity("local-post", ACCOUNT, OTHER, "owner_csv")
        result = self.run_check(apply=True)
        self.assertEqual(result["reason"], "registered_identity_mismatch")
        self.assertEqual(self.store.post("local-post")["x_id"], OTHER)
        self.assertEqual(self.store.post("local-post")["identity_basis"], "owner_csv")

    def test_matching_owner_binding_is_preserved_without_relabeling_its_basis(self):
        self.store.bind_identity("local-post", ACCOUNT, XID, "owner_csv")
        result = self.run_check(apply=True)
        self.assertEqual(result["status"], "already_bound", result)
        self.assertFalse(result["applied"])
        self.assertEqual(self.store.post("local-post")["identity_basis"], "owner_csv")

    def test_known_binding_to_quoted_source_is_rejected_before_http(self):
        self.store.bind_identity("local-post", ACCOUNT, QUOTE_ID, "owner_csv")
        result = self.run_check(apply=True)
        self.assertEqual(result["reason"], "registered_identity_mismatch")
        self.assertEqual(result["buffer_requests"], 0)

    def test_legacy_plain_text_is_not_reinterpreted_as_native_quote(self):
        self.db = Database("sqlite:///:memory:", initialize=True)
        self.addCleanup(self.db.close)
        self.store = PublisherAnalyticsStore(self.db)
        self.store.install_local()
        self.seed(native=True, pinned=False)
        self.http.post["externalLink"] = "https://x.com/source/status/" + QUOTE_ID
        rejected = self.run_check(apply=True)
        self.assertEqual(rejected["reason"], "quoted_source_is_not_own_post")
        self.assert_unbound()
        self.http.post["externalLink"] = "https://x.com/owner/status/" + XID
        result = self.run_check(apply=True)
        self.assertEqual(result["status"], "bound", result)
        self.assertFalse(result["native_quote"])
        self.assertEqual(self.store.post("local-post")["text"], self.post["text"])
        self.assertIn(QUOTE_ID, self.post["text"])

    def test_native_quote_url_must_agree_with_its_id(self):
        self.http.post["metadata"]["retweet"]["url"] = "https://x.com/other/status/" + XID
        result = self.run_check(apply=True)
        self.assertEqual(result["reason"], "buffer_quote_identity_mismatch")
        self.assert_unbound()

    def test_corrupt_publisher_hash_or_publication_marker_blocks_before_http(self):
        original = self.db.one("SELECT text_hash,evidence_json FROM posts WHERE id='local-post'")
        for column, value in (("text_hash", "0" * 64),
                              ("evidence_json", json.dumps({"publication": {"version": 999}}))):
            with self.subTest(column=column):
                self.db.execute(f"UPDATE posts SET {column}=? WHERE id='local-post'", (value,))
                result = self.run_check(apply=True)
                self.assertEqual(result["status"], "blocked")
                self.assertEqual(result["buffer_requests"], 0)
                self.db.execute(f"UPDATE posts SET {column}=? WHERE id='local-post'", (original[column],))
        self.assert_unbound()

    def test_publisher_change_during_http_is_rechecked_inside_binding_transaction(self):
        self.http.on_post = lambda: self.db.execute("UPDATE posts SET buffer_id='changed' WHERE id='local-post'")
        result = self.run_check(apply=True)
        self.assertEqual(result["reason"], "publisher_receipt_changed")
        self.assertEqual(result["buffer_requests"], 2)
        self.assert_unbound()

    def test_registered_change_during_http_is_rechecked_inside_binding_transaction(self):
        self.http.on_post = lambda: self.store.execute("UPDATE analytics_posts SET account_id=? WHERE id='local-post'", (OTHER,))
        result = self.run_check(apply=True)
        self.assertEqual(result["reason"], "registered_publication_mismatch")
        self.assert_unbound()

    def test_headroom_blocks_atomically_before_transport_and_counts_partial_reads(self):
        self.cfg["buffer"]["daily_request_budget"] = 11
        result = self.run_check(apply=True)
        self.assertEqual(result["reason"], "existing_buffer_budget_or_cooldown")
        self.assertEqual(result["buffer_requests"], 1)
        self.assertEqual(self.db.api_total("buffer", NOW - timedelta(days=1))["calls"], 1)
        again = self.run_check("account")
        self.assertEqual(again["buffer_requests"], 0)
        self.assertEqual(again["reason"], "existing_buffer_budget_or_cooldown")
        self.assert_unbound()

    def test_headroom_is_reserved_in_every_original_provider_window(self):
        original = copy.deepcopy(self.cfg["buffer"])
        for window in ("daily_request_budget", "monthly_request_budget", "quarter_hour_request_budget"):
            with self.subTest(window=window):
                self.cfg["buffer"] = {**original, window: 10}
                result = self.run_check("account")
                self.assertEqual(result["reason"], "existing_buffer_budget_or_cooldown")
                self.assertEqual(result["buffer_requests"], 0)
        self.assertEqual(self.http.calls, [])
        self.assertEqual(self.db.api_total("buffer", NOW - timedelta(days=30))["calls"], 0)

    def test_existing_cooldown_blocks_without_read_or_new_ledger_reservation(self):
        self.db.defer("buffer", NOW, 3600)
        before = self.db.conn.total_changes
        result = self.run_check("account")
        self.assertEqual(result["reason"], "existing_buffer_budget_or_cooldown")
        self.assertEqual(result["buffer_requests"], 0)
        self.assertEqual(self.db.conn.total_changes, before)
        self.assertEqual(self.http.calls, [])

    def test_provider_failure_is_not_retried_or_printed_and_retains_request_count(self):
        self.http.error = RemoteError(KEY + " private remote payload", status=429, retry_after=240)
        result = self.run_check("account")
        self.assertEqual(result["buffer_requests"], 1)
        self.assertEqual(result["reason"], "existing_buffer_budget_or_cooldown")
        self.assertTrue(self.db.cooldown("buffer", NOW))
        self.assertNotIn(KEY, json.dumps(result))
        self.assertNotIn("private remote payload", json.dumps(result))
        self.assertEqual(len(self.http.calls), 1)

    def test_connection_close_failure_preserves_completed_binding_and_request_counts(self):
        with (patch.object(BOOT, "_connection", return_value=self.db),
              patch.object(self.db, "close", side_effect=RuntimeError(KEY + " private close failure"))):
            result = self.run_check(publisher=None, apply=True)
        self.assertEqual(result["status"], "bound", result)
        self.assertTrue(result["applied"])
        self.assertEqual(result["buffer_requests"], 2)
        self.assertTrue(result["buffer_ledger_may_have_changed"])
        self.assertEqual(result["cleanup_notice"], "publisher_database_close_failed")
        self.assertEqual(self.store.post("local-post")["x_id"], XID)
        self.assertNotIn(KEY, json.dumps(result))


if __name__ == "__main__":
    unittest.main()
