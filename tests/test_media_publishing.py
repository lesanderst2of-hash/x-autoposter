"""Source attachments, delivery fallback and durable checkpoint regression tests.

All Buffer responses are fixtures; these tests never publish or fetch media.
"""

import copy
import json
from datetime import timedelta

from test_system import Base, NOW, StubHTTP
from test_source_media import fixture_media_config
from xautoposter.ai import BudgetExceeded, ContentResponseError
from xautoposter.buffer import AmbiguousDelivery, Buffer, DefinitiveRejection, QueueFull
from xautoposter.demo import news_fixtures
from xautoposter.media import normalize_media, select_post_media
from xautoposter.util import digest, iso


def source_news(now=NOW, media_type="image", suffix="png"):
    [item] = news_fixtures(now, count=1)
    item["url"] = "https://example.com/event/0/0"
    item["id"] = digest(item["url"])
    item["media"] = [{
        "type": media_type, "url": "https://cdn.example.com/source." + suffix,
        "source_url": item["url"],
    }]
    return item


def source_post(item):
    return {
        "text": "A short sourced update.\n" + item["url"],
        "evidence_json": json.dumps({
            "news": [item], "media": item["media"],
            "claims": [{"source_id": item["id"], "quote": item["summary"],
                        "statement": item["summary"]}],
        }),
    }


def accepted(post, due=NOW):
    return {"data": {"createPost": {
        "__typename": "PostActionSuccess",
        "post": {"id": "buffer-fixture", "channelId": "chan", "text": post["text"],
                 "dueAt": iso(due), "status": "scheduled"},
    }}}


def rejected(kind="InvalidInputError", message="Unable to fetch image dimensions"):
    return {"data": {"createPost": {"__typename": kind, "message": message}}}


class SourceMediaBufferTests(Base):
    def setUp(self):
        super().setUp()
        fixtures = [source_news(), source_news(media_type="video", suffix="mp4"),
                    source_news(media_type="gif", suffix="gif")]
        self.cfg["editorial"]["source_media_permissions"] = fixture_media_config(fixtures)[
            "editorial"]["source_media_permissions"]

    def client(self, responses):
        self.http = StubHTTP(responses)
        return Buffer("fixture-key", "org", "chan", self.http, self.db, self.cfg)

    def inputs(self):
        return [call[1]["payload"]["variables"]["input"] for call in self.http.calls]

    def test_source_image_uses_current_asset_schema_and_original_attribution(self):
        news = source_news()
        news["media"][0]["alt_text"] = "Source figure"
        post = source_post(news)
        remote = self.client([accepted(post)]).create(post, NOW, NOW)
        [sent] = self.inputs()
        self.assertEqual(sent["assets"], [{"image": {
            "url": news["media"][0]["url"], "metadata": {"altText": "Source figure"},
        }}])
        self.assertEqual(sent["text"], post["text"])
        self.assertFalse(sent["needsApproval"])
        self.assertFalse(sent["saveToDraft"])
        self.assertEqual(remote["_media_delivery"], "attached")

    def test_video_and_gif_use_supported_variant_without_video_thumbnail(self):
        for kind, suffix, variant in (("video", "mp4", "video"), ("gif", "gif", "image")):
            with self.subTest(kind=kind):
                news = source_news(media_type=kind, suffix=suffix)
                news["media"][0]["thumbnail_url"] = "https://cdn.example.com/preview.jpg"
                post = source_post(news)
                self.client([accepted(post)]).create(post, NOW, NOW)
                [sent] = self.inputs()
                self.assertEqual(sent["assets"], [{variant: {"url": news["media"][0]["url"]}}])

    def test_uncited_or_unrecorded_or_unattributed_media_is_omitted(self):
        original = source_news()
        for mode in ("uncited", "unrecorded", "unattributed", "invented", "unsafe"):
            with self.subTest(mode=mode):
                post = source_post(original)
                evidence = json.loads(post["evidence_json"])
                if mode == "uncited":
                    evidence["claims"] = []
                elif mode == "unrecorded":
                    evidence.pop("media")
                elif mode == "unattributed":
                    post["text"] = "A short update without a source link."
                elif mode == "invented":
                    evidence["media"][0]["url"] = "https://cdn.example.com/unrelated.png"
                else:
                    evidence["media"][0]["url"] = "https://127.0.0.1/private.png"
                    evidence["news"][0]["media"] = evidence["media"]
                post["evidence_json"] = json.dumps(evidence)
                self.client([accepted(post)]).create(post, NOW, NOW)
                self.assertEqual(self.inputs()[0]["assets"], [])

    def test_operator_can_disable_attachments_without_blocking_text(self):
        self.cfg["editorial"]["include_source_media"] = False
        post = source_post(source_news())
        self.client([accepted(post)]).create(post, NOW, NOW)
        self.assertEqual(self.inputs()[0]["assets"], [])

    def test_cached_or_self_asserted_rights_cannot_bypass_removed_operator_permission(self):
        item = source_news()
        selected = select_post_media([item], self.cfg)
        item["media"] = selected
        post = source_post(item)
        original = copy.deepcopy(post)
        self.cfg["editorial"].pop("source_media_permissions")
        result = self.client([accepted(post)]).create(post, NOW, NOW)
        [sent] = self.inputs()
        self.assertEqual(sent["assets"], [])
        self.assertEqual(sent["text"], post["text"])
        self.assertEqual(post, original)
        self.assertNotIn("_media_delivery", result)
        self.assertEqual(self.db.api_total("buffer", NOW)["calls"], 1)

    def test_unknown_legacy_ready_media_keeps_its_approval_and_body(self):
        self.cfg["editorial"].pop("source_media_permissions")
        legacy = self.seed("legacy-media")
        source = source_post(source_news())
        evidence = json.loads(source["evidence_json"])
        evidence["policy_hash"] = self.pipeline.policy_hash()
        self.db.execute("UPDATE posts SET text=?,evidence_json=? WHERE id=?",
                        (source["text"], json.dumps(evidence), legacy["id"]))
        [before] = self.db.posts(["ready"])
        self.assertIsNone(self.pipeline.post_policy_reason(before, NOW))
        self.client([accepted(before)]).create(before, NOW, NOW)
        self.assertEqual(self.inputs()[0]["assets"], [])
        self.assertEqual(self.inputs()[0]["text"], before["text"])
        self.assertEqual(self.db.posts(["ready"]), [before])

    def test_definite_media_validation_failure_retries_same_text_once(self):
        post = source_post(source_news())
        result = self.client([rejected(), accepted(post)]).create(post, NOW, NOW)
        first, fallback = self.inputs()
        self.assertTrue(first["assets"])
        self.assertEqual(fallback["assets"], [])
        self.assertEqual({**first, "assets": []}, fallback)
        self.assertEqual(result["_media_delivery"], "text_fallback")
        self.assertEqual(self.db.api_total("buffer", NOW)["calls"], 2)

    def test_other_definite_errors_do_not_trigger_media_retry(self):
        post = source_post(source_news())
        for kind, message, expected in (
            ("InvalidInputError", "Invalid dueAt", DefinitiveRejection),
            ("UnauthorizedError", "Image access denied", DefinitiveRejection),
            ("LimitReachedError", "Media queue is full", QueueFull),
        ):
            with self.subTest(kind=kind):
                with self.assertRaises(expected):
                    self.client([rejected(kind, message)]).create(post, NOW, NOW)
                self.assertEqual(len(self.inputs()), 1)

    def test_uncertain_outcomes_never_trigger_a_second_create(self):
        post = source_post(source_news())
        malformed = accepted(post)
        malformed["data"]["createPost"]["post"] = None
        for response in (
            rejected("UnexpectedError", "Media processing interrupted"),
            rejected("RestProxyError", "Video upstream disconnected"),
            {"errors": [{"message": "image resolver failed"}], "data": {}},
            {"data": {"createPost": None}}, malformed,
        ):
            with self.subTest(response=response):
                with self.assertRaises(AmbiguousDelivery):
                    self.client([response]).create(post, NOW, NOW)
                self.assertEqual(len(self.inputs()), 1)

    def test_failure_after_fallback_does_not_create_a_third_post(self):
        post = source_post(source_news())
        with self.assertRaises(AmbiguousDelivery):
            self.client([rejected(), rejected("UnexpectedError", "Upstream failed")]).create(post, NOW, NOW)
        self.assertEqual(len(self.inputs()), 2)

    def test_pause_after_definite_media_rejection_prevents_fallback(self):
        post = source_post(source_news())
        client = self.client([rejected()])
        original = self.http.json

        def paused_response(*args, **kwargs):
            response = original(*args, **kwargs)
            self.db.set_paused(True, "operator pause", NOW)
            return response

        self.http.json = paused_response
        with self.assertRaises(BudgetExceeded):
            client.create(post, NOW, NOW)
        self.assertEqual(len(self.inputs()), 1)


class SourceMediaPipelineTests(Base):
    def setUp(self):
        super().setUp()
        self.cfg["editorial"]["source_media_permissions"] = fixture_media_config([source_news()])[
            "editorial"]["source_media_permissions"]

    def test_current_source_media_reaches_durable_post_without_schema_change(self):
        item = source_news()
        self.collector.collect = lambda now: [item]
        outcome = self.pipeline.run(NOW)
        self.assertEqual(outcome["submitted"], 1)
        self.assertEqual(outcome["posts_with_media"], 1)
        [post] = self.db.posts(["queued"])
        evidence = json.loads(post["evidence_json"])
        self.assertEqual(normalize_media(evidence["media"]), item["media"])
        self.assertEqual(evidence["media"][0]["rights"]["verified_by"], "operator_config")
        self.assertEqual(evidence["media"][0]["rights"]["source_url"], item["url"])
        self.assertEqual(evidence["news"][0]["media"], item["media"])
        self.assertEqual(self.db.one("SELECT MAX(version) AS v FROM schema_version")["v"], 2)

    def test_unknown_rights_keep_text_eligible_without_an_extra_model_stage(self):
        self.cfg["editorial"].pop("source_media_permissions")
        item = source_news()
        self.collector.collect = lambda now: [item]
        outcome = self.pipeline.run(NOW)
        self.assertEqual(outcome["submitted"], 1)
        self.assertEqual(self.ai.calls, 3)
        [post] = self.db.posts(["queued"])
        evidence = json.loads(post["evidence_json"])
        self.assertNotIn("media", evidence)
        self.assertEqual(evidence["news"][0]["media"], item["media"])
        self.assertIn(item["url"], post["text"])
        self.assertTrue(evidence["claims"])

    def test_changed_source_text_does_not_pair_new_media_with_cached_facts(self):
        item = source_news()
        self.db.add_news([item], NOW)
        self.collector.collect = lambda now: [{**item, "summary": "The source now describes a different result."}]
        outcome = self.pipeline.run(NOW)
        self.assertEqual(outcome["submitted"], 1)
        [post] = self.db.posts(["queued"])
        self.assertNotIn("media", json.loads(post["evidence_json"]))

    def test_media_survives_resuming_a_drafted_checkpoint(self):
        self.collector.collect = lambda now: [source_news()]
        audit = self.ai.audit

        def interrupted_audit(*args):
            raise ContentResponseError()

        self.ai.audit = interrupted_audit
        first = {"generated": 0}
        with self.assertRaises(ContentResponseError):
            self.pipeline.generate(NOW, "first", 1, first)
        job = self.db.content_job(self.pipeline.content_config_hash(), NOW)
        self.assertEqual(job["status"], "drafted")
        self.collector.collect = lambda now: []
        self.ai.audit = audit
        later = {"generated": 0}
        self.pipeline.generate(NOW + timedelta(minutes=5), "resumed", 1, later)
        self.assertEqual(later["generated"], 1)
        [post] = self.db.posts(["ready"])
        self.assertEqual(len(json.loads(post["evidence_json"])["media"]), 1)

    def test_fallback_receipt_preserves_approved_evidence_and_media(self):
        self.collector.collect = lambda now: [source_news()]
        create = self.buffer.create
        self.buffer.create = lambda *args: {**create(*args), "_media_delivery": "text_fallback"}
        outcome = self.pipeline.run(NOW)
        self.assertEqual(outcome["submitted"], 1)
        self.assertEqual(outcome["media_text_fallbacks"], 1)
        [post] = self.db.posts(["queued"])
        evidence = json.loads(post["evidence_json"])
        self.assertEqual(evidence["media_delivery"], {"status": "text_fallback", "reason": "media_rejected"})
        self.assertEqual(len(evidence["media"]), 1)
        self.assertTrue(evidence["claims"])
        self.assertIn(evidence["news"][0]["url"], post["text"])
