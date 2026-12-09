"""Native quote delivery and recovery tests; no requests leave the fixtures.

Responses are built independently of the publication helper so missing quote
identity, old raw-text receipts, and malformed successes cannot validate each
other merely by sharing the same implementation.
"""

import copy
import json
from datetime import timedelta
from unittest.mock import patch

from test_system import Base, NOW, StubHTTP
from xautoposter.buffer import AmbiguousDelivery, Buffer, DefinitiveRejection
from xautoposter.demo import news_fixtures
from xautoposter.publication import pin_publication, publication_for
from xautoposter.transport import RemoteError
from xautoposter.util import digest, iso, normalize, weighted_length


SOURCE_ID = "1870000000000000000"
SOURCE_URL = "https://x.com/i/web/status/" + SOURCE_ID
BODY = "A public record makes the underlying measurement assumptions inspectable."
DUE = NOW + timedelta(hours=1)


def source_news(*, kind="image", url=SOURCE_URL):
    [item] = news_fixtures(NOW, count=1)
    item["id"], item["url"] = digest(url), url
    suffix = {"image": "png", "video": "mp4", "gif": "gif"}[kind]
    item["media"] = [{
        "type": kind, "url": "https://cdn.example.com/source." + suffix,
        "source_url": url,
    }]
    return item


def approved_post(*, body=BODY, item=None):
    item = item or source_news()
    return {
        "text": body + "\n" + item["url"],
        "evidence_json": json.dumps({
            "news": [item], "media": item["media"],
            "claims": [{"source_id": item["id"], "statement": item["summary"],
                        "quote": item["summary"]}],
        }),
    }


def quote_remote(*, text=BODY, quote_id=SOURCE_ID, channel="chan", due=DUE):
    remote = {
        "id": "buffer-quote-fixture", "channelId": channel, "text": text,
        "status": "scheduled", "dueAt": iso(due), "createdAt": iso(NOW),
        "sentAt": None,
    }
    if quote_id is not None:
        remote["metadata"] = {"__typename": "TwitterPostMetadata", "retweet": {
            "id": quote_id, "url": "https://x.com/i/web/status/" + quote_id,
        }}
    return remote


def accepted(remote):
    return {"data": {"createPost": {"__typename": "PostActionSuccess", "post": remote}}}


def rejected(kind="InvalidInputError", message="Original quote is unavailable"):
    return {"data": {"createPost": {"__typename": kind, "message": message}}}


class NativeQuoteBufferTests(Base):
    def client(self, responses):
        self.http = StubHTTP(responses)
        return Buffer("fixture-key", "org", "chan", self.http, self.db, self.cfg)

    def inputs(self):
        return [call[1]["payload"]["variables"]["input"] for call in self.http.calls]

    def test_native_payload_separates_comment_and_quote_identity(self):
        post = approved_post()
        before = copy.deepcopy(post)
        result = self.client([accepted(quote_remote())]).create(post, DUE, NOW)
        [sent] = self.inputs()
        self.assertEqual(sent["text"], BODY)
        self.assertEqual(sent["metadata"], {"twitter": {"retweet": {
            "id": SOURCE_ID, "comment": BODY,
        }}})
        self.assertEqual(sent["dueAt"], iso(DUE))
        self.assertEqual(sent["mode"], "customScheduled")
        self.assertEqual(sent["schedulingType"], "automatic")
        self.assertFalse(sent["needsApproval"])
        self.assertFalse(sent["saveToDraft"])
        self.assertEqual(result["metadata"]["retweet"]["id"], SOURCE_ID)
        self.assertEqual(post, before)

    def test_quote_source_images_video_and_gif_are_not_reuploaded(self):
        for kind in ("image", "video", "gif"):
            with self.subTest(kind=kind):
                post = approved_post(item=source_news(kind=kind))
                client = self.client([accepted(quote_remote())])
                with patch.object(client, "_source_media", side_effect=AssertionError("duplicate upload")):
                    result = client.create(post, DUE, NOW)
                self.assertEqual(self.inputs()[0]["assets"], [])
                self.assertNotIn("_media_delivery", result)
                self.assertTrue(json.loads(post["evidence_json"])["media"])

    def test_missing_quote_identity_is_ambiguous_without_second_create(self):
        for metadata in (None, {}, {"retweet": None}, {"retweet": {}}, {"retweet": {"url": SOURCE_URL}}):
            with self.subTest(metadata=metadata):
                remote = quote_remote()
                remote["metadata"] = metadata
                with self.assertRaises(AmbiguousDelivery):
                    self.client([accepted(remote)]).create(approved_post(), DUE, NOW)
                self.assertEqual(len(self.inputs()), 1)

    def test_wrong_quote_identity_is_ambiguous_even_with_same_text_and_url(self):
        remote = quote_remote(quote_id="1870000000000000008")
        remote["metadata"]["retweet"]["url"] = SOURCE_URL
        with self.assertRaises(AmbiguousDelivery):
            self.client([accepted(remote)]).create(approved_post(), DUE, NOW)
        self.assertEqual(len(self.inputs()), 1)

    def test_raw_text_or_changed_comment_success_is_ambiguous(self):
        post = approved_post()
        for text in (post["text"], BODY + " altered"):
            with self.subTest(text=text):
                with self.assertRaises(AmbiguousDelivery):
                    self.client([accepted(quote_remote(text=text))]).create(post, DUE, NOW)
                self.assertEqual(len(self.inputs()), 1)

    def test_native_quote_rejection_never_falls_back_to_plain_text(self):
        for message in ("Original quote is unavailable", "Image on quoted post is unavailable"):
            with self.subTest(message=message):
                with self.assertRaises(DefinitiveRejection):
                    self.client([rejected(message=message)]).create(approved_post(), DUE, NOW)
                [sent] = self.inputs()
                self.assertEqual(sent["metadata"]["twitter"]["retweet"]["id"], SOURCE_ID)
                self.assertNotIn(SOURCE_URL, sent["text"])

    def test_quote_timeout_and_resolver_errors_never_retry(self):
        for response in (
            RemoteError("fixture timeout", status=503),
            {"errors": [{"message": "resolver failed after acceptance"}], "data": {}},
            rejected("UnexpectedError", "upstream unknown"),
        ):
            with self.subTest(response=response):
                with self.assertRaises(AmbiguousDelivery):
                    self.client([response]).create(approved_post(), DUE, NOW)
                self.assertEqual(len(self.inputs()), 1)

    def test_ordinary_article_keeps_link_and_approved_media(self):
        item = source_news(url="https://example.com/article")
        self.cfg["editorial"]["source_media_permissions"] = [{
            "source_url": item["url"], "media_url": item["media"][0]["url"],
            "scope": "x_attachment", "basis": "permission",
            "reference": "offline-fixture-operator-permission",
        }]
        post = approved_post(item=item)
        result = self.client([accepted(quote_remote(text=post["text"], quote_id=None))]).create(post, DUE, NOW)
        [sent] = self.inputs()
        self.assertEqual(sent["text"], post["text"])
        self.assertNotIn("metadata", sent)
        self.assertEqual(sent["assets"], [{"image": {"url": item["media"][0]["url"]}}])
        self.assertEqual(result["_media_delivery"], "attached")

    def test_quote_uses_wire_length_without_unneeded_subscription_query(self):
        body = "a" * 270
        post = approved_post(body=body)
        self.assertGreater(weighted_length(post["text"]), 280)
        self.client([accepted(quote_remote(text=body))]).create(post, DUE, NOW)
        [sent] = self.inputs()
        self.assertEqual(sent["text"], body)
        self.assertEqual(weighted_length(sent["text"]), 270)

    def test_invalid_persisted_intent_fails_before_any_mutation(self):
        post = pin_publication(approved_post())
        evidence = json.loads(post["evidence_json"])
        evidence["publication"]["quote_id"] = "1870000000000000008"
        post["evidence_json"] = json.dumps(evidence)
        client = self.client([])
        with self.assertRaises(ValueError):
            client.create(post, DUE, NOW)
        self.assertEqual(self.http.calls, [])


class QuoteStateBase(Base):
    def seed_quote(self, *, body=BODY):
        post = self.seed(100)
        approved = approved_post(body=body)
        evidence = json.loads(approved["evidence_json"])
        evidence["policy_hash"] = self.pipeline.policy_hash()
        self.db.execute(
            "UPDATE posts SET text=?,text_hash=?,evidence_json=? WHERE id=?",
            (approved["text"], digest(normalize(approved["text"])), json.dumps(evidence), post["id"]),
        )
        self.collector.count = 0
        return self.db.posts(["ready"])[0]

    def row(self, post):
        return self.db.one("SELECT * FROM posts WHERE id=?", (post["id"],))


class NativeQuotePipelineTests(QuoteStateBase):
    def test_generation_preserves_body_claims_and_native_source_media_without_upload(self):
        item = source_news()
        self.collector.collect = lambda now: [item]
        outcome = self.pipeline.run(NOW)
        self.assertEqual(outcome["submitted"], 1)
        self.assertEqual(outcome["quoted_posts_submitted"], 1)
        [post] = self.db.posts(["queued"])
        evidence = json.loads(post["evidence_json"])
        # The native post embeds its original; no re-upload grant is needed or invented.
        self.assertNotIn("media", evidence)
        self.assertEqual(evidence["news"][0]["media"], item["media"])
        self.assertEqual(evidence["claims"][0]["source_id"], item["id"])
        self.assertTrue(post["text"].endswith("\n" + SOURCE_URL))
        self.assertEqual(evidence["publication"]["text"], post["text"].rsplit("\n", 1)[0])
        self.assertEqual(evidence["publication"]["quote_id"], SOURCE_ID)
        self.assertNotIn(SOURCE_URL, self.buffer.remote[0]["text"])

    def test_accepted_timeout_recovers_one_native_post_without_resend(self):
        post = self.seed_quote()
        self.buffer.mode = "timeout_accepted"
        self.assertEqual(self.pipeline.run(NOW)["status"], "paused")
        self.assertEqual(self.row(post)["status"], "uncertain")
        self.assertEqual(json.loads(self.row(post)["evidence_json"])["publication"]["quote_id"], SOURCE_ID)
        self.buffer.mode = "ok"
        self.pipeline.run(NOW + timedelta(minutes=3))
        self.assertEqual(self.row(post)["status"], "queued")
        self.assertEqual(self.buffer.create_calls, 1)
        self.assertEqual(len(self.buffer.remote), 1)

    def test_crash_after_native_acceptance_recovers_persisted_intent_once(self):
        post = self.seed_quote()
        original = self.db.update_post

        def interrupted(post_id, now, **fields):
            if fields.get("status") == "queued":
                raise RuntimeError("fixture crash after acceptance")
            return original(post_id, now, **fields)

        with patch.object(self.db, "update_post", side_effect=interrupted):
            with self.assertRaises(RuntimeError):
                self.pipeline.run(NOW)
        self.assertEqual(self.row(post)["status"], "sending")
        self.assertEqual(json.loads(self.row(post)["evidence_json"])["publication"]["quote_id"], SOURCE_ID)
        self.pipeline.run(NOW + timedelta(minutes=3))
        self.assertEqual(self.row(post)["status"], "queued")
        self.assertEqual(self.buffer.create_calls, 1)

    def test_missing_quote_in_receipt_remains_uncertain_across_runs(self):
        post = self.seed_quote()
        self.buffer.mode = "timeout_accepted"
        self.pipeline.run(NOW)
        self.buffer.remote[0].pop("metadata")
        self.buffer.mode = "ok"
        for minute in (3, 6):
            self.db.set_paused(False, "fixture recovery attempt", NOW)
            self.pipeline.run(NOW + timedelta(minutes=minute))
            self.assertEqual(self.row(post)["status"], "uncertain")
            self.assertTrue(self.db.paused()["paused"])
        self.assertEqual(self.buffer.create_calls, 1)

    def test_wrong_quote_in_receipt_does_not_match_by_comment_alone(self):
        post = self.seed_quote()
        self.buffer.mode = "timeout_accepted"
        self.pipeline.run(NOW)
        self.buffer.remote[0]["metadata"]["retweet"]["id"] = "1870000000000000008"
        self.pipeline.run(NOW + timedelta(minutes=3))
        self.assertEqual(self.row(post)["status"], "uncertain")
        self.assertEqual(self.buffer.create_calls, 1)

    def test_new_native_intent_never_recovers_using_legacy_raw_text(self):
        post = self.seed_quote()
        self.buffer.mode = "timeout_accepted"
        self.pipeline.run(NOW)
        self.buffer.remote[0]["text"] = post["text"]
        self.buffer.remote[0].pop("metadata")
        self.pipeline.run(NOW + timedelta(minutes=3))
        self.assertEqual(self.row(post)["status"], "uncertain")
        self.assertEqual(self.buffer.create_calls, 1)

    def test_unpinned_legacy_uncertain_receipt_recovers_exact_raw_text(self):
        post = self.seed_quote()
        self.assertTrue(self.db.claim(post["id"], DUE, NOW))
        self.db.update_post(post["id"], NOW, status="uncertain")
        self.buffer.remote = [quote_remote(text=post["text"], quote_id=None, channel=self.buffer.channel)]
        self.db.set_paused(True, "fixture legacy recovery", NOW)
        self.pipeline.run(NOW + timedelta(minutes=3))
        recovered = self.row(post)
        self.assertEqual(recovered["status"], "queued")
        self.assertEqual(recovered["text"], post["text"])
        self.assertNotIn("publication", json.loads(recovered["evidence_json"]))
        self.assertEqual(self.buffer.create_calls, 0)

    def test_unpinned_legacy_queued_known_id_keeps_original_representation(self):
        post = self.seed_quote()
        self.assertTrue(self.db.claim(post["id"], DUE, NOW))
        remote = quote_remote(text=post["text"], quote_id=None, channel=self.buffer.channel)
        self.db.update_post(post["id"], NOW, status="queued", buffer_id=remote["id"])
        remote.update(status="sent", sentAt=iso(NOW + timedelta(minutes=1)))
        self.buffer.remote = [remote]
        self.db.set_paused(True, "fixture legacy recovery", NOW)
        self.pipeline.run(NOW + timedelta(minutes=3))
        self.assertEqual(self.row(post)["status"], "published")
        self.assertNotIn("publication", json.loads(self.row(post)["evidence_json"]))
        self.assertEqual(self.buffer.create_calls, 0)

    def test_preclaim_length_gate_receives_short_comment_not_raw_evidence(self):
        body = "a" * 270
        post = self.seed_quote(body=body)
        checks = []

        def check_length(text, now):
            checks.append(text)
            self.assertLessEqual(weighted_length(text), 280)
            self.assertEqual(self.row(post)["status"], "ready")

        self.buffer.ensure_platform_length = check_length
        result = self.pipeline.run(NOW)
        self.assertEqual(result["submitted"], 1)
        self.assertEqual(checks, [body])
        self.assertGreater(weighted_length(self.row(post)["text"]), 280)

    def test_failed_claim_prevents_remote_create_and_does_not_pin_evidence(self):
        post = self.seed_quote()
        with patch.object(self.db, "claim", return_value=False) as claim:
            result = self.pipeline.run(NOW)
        self.assertEqual(result["submitted"], 0)
        self.assertEqual(claim.call_count, 1)
        self.assertEqual(self.buffer.create_calls, 0)
        self.assertEqual(self.row(post)["status"], "ready")
        self.assertEqual(self.row(post)["evidence_json"], post["evidence_json"])

    def test_dry_run_exposes_quote_preview_without_durable_claim_or_upload(self):
        post = self.seed_quote()
        result = self.pipeline.run(NOW, dry_run=True)
        [preview] = result["preview"]
        self.assertEqual(preview["text"], BODY)
        self.assertEqual(preview["quote_url"], SOURCE_URL)
        self.assertEqual(preview["media"], [])
        self.assertEqual(self.row(post)["status"], "ready")
        self.assertEqual(self.row(post)["evidence_json"], post["evidence_json"])
        self.assertEqual(self.buffer.create_calls, 0)


class NativeQuoteClaimTests(QuoteStateBase):
    def test_claim_persists_intent_and_sending_state_together(self):
        post = self.seed_quote()
        intent = publication_for(post)
        self.assertTrue(self.db.claim(post["id"], DUE, NOW, publication=intent))
        stored = self.row(post)
        self.assertEqual(stored["status"], "sending")
        self.assertEqual(stored["submitted_at"], iso(NOW))
        self.assertEqual(stored["due_at"], iso(DUE))
        evidence = json.loads(stored["evidence_json"])
        self.assertEqual(evidence.pop("publication"), intent)
        self.assertEqual(evidence, json.loads(post["evidence_json"]))
        self.assertEqual(stored["text"], post["text"])

    def test_nonready_claim_cannot_replace_existing_intent(self):
        post = self.seed_quote()
        self.assertTrue(self.db.claim(post["id"], DUE, NOW, publication=publication_for(post)))
        before = self.row(post)
        different = publication_for(post, legacy_if_unpinned=True)
        self.assertFalse(self.db.claim(post["id"], DUE + timedelta(hours=1), NOW, publication=different))
        self.assertEqual(self.row(post), before)

    def test_invalid_marker_rolls_back_without_a_partial_sending_row(self):
        post = self.seed_quote()
        invalid = {**publication_for(post), "text": "unapproved replacement"}
        with self.assertRaises(ValueError):
            self.db.claim(post["id"], DUE, NOW, publication=invalid)
        self.assertEqual(self.row(post)["status"], "ready")
        self.assertIsNone(self.row(post)["due_at"])
        self.assertIsNone(self.row(post)["submitted_at"])
        self.assertEqual(self.row(post)["evidence_json"], post["evidence_json"])

    def test_database_failure_rolls_back_both_marker_and_delivery_state(self):
        post = self.seed_quote()
        execute = self.db.execute

        def fail_claim_update(sql, params=()):
            if sql.startswith("UPDATE posts SET status='sending'"):
                raise RuntimeError("fixture database write failed")
            return execute(sql, params)

        with patch.object(self.db, "execute", side_effect=fail_claim_update):
            with self.assertRaises(RuntimeError):
                self.db.claim(post["id"], DUE, NOW, publication=publication_for(post))
        self.assertEqual(self.row(post)["status"], "ready")
        self.assertIsNone(self.row(post)["submitted_at"])
        self.assertEqual(self.row(post)["evidence_json"], post["evidence_json"])

    def test_stale_quote_cannot_claim_after_stored_evidence_changes(self):
        post = self.seed_quote()
        intent = publication_for(post)
        evidence = json.loads(post["evidence_json"])
        evidence["claims"] = []
        encoded = json.dumps(evidence)
        self.db.execute("UPDATE posts SET evidence_json=? WHERE id=?", (encoded, post["id"]))
        with self.assertRaises(ValueError):
            self.db.claim(post["id"], DUE, NOW, publication=intent)
        self.assertEqual(self.row(post)["status"], "ready")
        self.assertIsNone(self.row(post)["submitted_at"])
        self.assertEqual(self.row(post)["evidence_json"], encoded)
