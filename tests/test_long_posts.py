"""X platform length gates use live channel metadata and never truncate drafts."""

import json
import tempfile
import unittest
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from xautoposter.ai import BudgetExceeded
from xautoposter.buffer import AmbiguousDelivery, Buffer, PlatformLengthRejected
from xautoposter.config import load
from xautoposter.database import Database
from xautoposter.demo import FixtureAI, FixtureBuffer, FixtureCollector, news_fixtures
from xautoposter.pipeline import Pipeline
from xautoposter.quality import draft_check
from xautoposter.transport import RemoteError
from xautoposter.util import digest, iso, normalize, safe_error, weighted_length


NOW = datetime(2026, 10, 12, 0, 0, tzinfo=UTC)
DUE = NOW + timedelta(hours=1)


def channel_response(subscription="Premium", *, metadata=True):
    channel = {
        "id": "channel",
        "organizationId": "organization",
        "service": "twitter",
        "timezone": "Asia/Shanghai",
        "isQueuePaused": False,
        "isDisconnected": False,
        "isLocked": False,
    }
    if metadata:
        channel["metadata"] = {
            "__typename": "TwitterMetadata", "subscriptionType": subscription,
        }
    return {"data": {"channel": channel}}


def creation_response(text, due=DUE):
    return {
        "data": {
            "createPost": {
                "__typename": "PostActionSuccess",
                "post": {
                    "id": "post",
                    "text": text,
                    "channelId": "channel",
                    "status": "scheduled",
                    "dueAt": iso(due),
                },
            },
        },
    }


class StubHTTP:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []

    def json(self, url, **kwargs):
        self.calls.append(kwargs["payload"])
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        if callable(response):
            response = response(kwargs["payload"])
        return response, {}

    def mutations(self):
        return [call for call in self.calls if "createPost" in call["query"]]


class LongPostTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database("sqlite:///" + self.temp.name + "/test.sqlite", initialize=True)
        self.cfg = load()

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def buffer(self, responses):
        http = StubHTTP(responses)
        api = Buffer("fixture-key", "organization", "channel", http, self.db, self.cfg)
        return api, http

    def test_premium_chinese_long_post_is_submitted_in_full_once(self):
        text = "我更在意这个变化会怎样影响实际使用。\n\n" + "中文观点与证据。" * 100
        post = {"text": text}
        api, http = self.buffer([channel_response(), creation_response(text)])
        self.assertEqual(api.create(post, DUE, NOW)["text"], text)
        self.assertEqual(len(http.mutations()), 1)
        self.assertEqual(http.mutations()[0]["variables"]["input"]["text"], text)
        self.assertEqual(post["text"], text)
        self.assertIn("... on TwitterMetadata { subscriptionType }", http.calls[0]["query"])

    def test_live_channel_eligibility_is_reused_without_another_query(self):
        text = "观点。" * 100
        api, http = self.buffer([channel_response(), creation_response(text)])
        api.channel_info(NOW)
        api.create({"text": text}, DUE, NOW)
        self.assertEqual(len(http.calls), 2)
        self.assertEqual(len(http.mutations()), 1)

    def test_official_paid_tiers_allow_long_posts(self):
        text = "中文" * 100
        for tier in ("Basic", "Premium", "Premium+", " premium "):
            with self.subTest(tier=tier):
                api, http = self.buffer([channel_response(tier), creation_response(text)])
                api.create({"text": text}, DUE, NOW)
                self.assertEqual(len(http.mutations()), 1)

    def test_free_long_post_is_retained_without_create_mutation(self):
        text = "中" * 141
        post = {"text": text}
        api, http = self.buffer([channel_response("Free")])
        with self.assertRaises(PlatformLengthRejected) as caught:
            api.create(post, DUE, NOW)
        self.assertEqual((caught.exception.length, caught.exception.limit), (282, 280))
        self.assertFalse(caught.exception.eligibility_unknown)
        self.assertIn("full draft retained", safe_error(caught.exception))
        self.assertEqual(post["text"], text)
        self.assertEqual(http.mutations(), [])

    def test_unverified_long_post_never_trusts_configured_subscription(self):
        self.cfg["buffer"]["subscriptionType"] = "Premium"
        text = "中" * 141
        wrong_metadata = channel_response("Premium")
        wrong_metadata["data"]["channel"]["metadata"]["__typename"] = "MastodonMetadata"
        for response in (
            channel_response(None), channel_response("unknown"),
            channel_response("enterprise"), channel_response(metadata=False), wrong_metadata,
        ):
            with self.subTest(response=response):
                post = {"text": text}
                api, http = self.buffer([response])
                with self.assertRaises(PlatformLengthRejected) as caught:
                    api.create(post, DUE, NOW)
                self.assertTrue(caught.exception.eligibility_unknown)
                self.assertEqual(post["text"], text)
                self.assertEqual(http.mutations(), [])

    def test_paid_platform_boundary_preserves_full_text(self):
        text = "中" * 12500
        api, http = self.buffer([channel_response(), creation_response(text)])
        api.create({"text": text}, DUE, NOW)
        self.assertEqual(http.mutations()[0]["variables"]["input"]["text"], text)

    def test_exceeding_largest_platform_limit_retains_full_draft_without_requests(self):
        text = "中" * 12501
        post = {"text": text}
        api, http = self.buffer([])
        with self.assertRaises(PlatformLengthRejected) as caught:
            api.create(post, DUE, NOW)
        self.assertEqual(caught.exception.limit, 25000)
        self.assertEqual(post["text"], text)
        self.assertEqual(http.calls, [])

    def test_normal_short_post_does_not_require_subscription_metadata(self):
        text = "中" * 140
        api, http = self.buffer([channel_response(metadata=False), creation_response(text)])
        api.channel_info(NOW)
        api.create({"text": text}, DUE, NOW)
        self.assertEqual(len(http.mutations()), 1)

    def test_short_post_keeps_direct_create_compatibility(self):
        text = "普通短帖"
        api, http = self.buffer([creation_response(text)])
        api.create({"text": text}, DUE, NOW)
        self.assertEqual(len(http.calls), 1)

    def test_failed_channel_refresh_discards_cached_eligibility(self):
        api, http = self.buffer([channel_response(), channel_response(None)])
        api.channel_info(NOW)
        api.channel_info(NOW)
        with self.assertRaises(PlatformLengthRejected):
            api.create({"text": "中" * 141}, DUE, NOW)
        self.assertEqual(http.mutations(), [])

    def test_channel_rate_limit_prevents_mutation_and_repeated_lookup(self):
        api, http = self.buffer([RemoteError("fixture", status=429, retry_after=3600)])
        post = {"text": "中" * 141}
        for _ in range(2):
            with self.assertRaises(BudgetExceeded):
                api.create(post, DUE, NOW)
        self.assertEqual(len(http.calls), 1)
        self.assertEqual(http.mutations(), [])

    def test_channel_failure_is_read_only_and_does_not_create(self):
        api, http = self.buffer([RemoteError("fixture", status=503)])
        with self.assertRaises(RemoteError):
            api.create({"text": "中" * 141}, DUE, NOW)
        self.assertEqual(http.mutations(), [])

    def test_mutation_rate_limit_is_not_retried(self):
        api, http = self.buffer([
            channel_response(), RemoteError("fixture", status=429, retry_after=3600),
        ])
        post = {"text": "中" * 141}
        for _ in range(2):
            with self.assertRaises(BudgetExceeded):
                api.create(post, DUE, NOW)
        self.assertEqual(len(http.mutations()), 1)

    def test_mutation_failure_stays_ambiguous_and_is_not_retried(self):
        api, http = self.buffer([channel_response(), RemoteError("fixture", status=503)])
        text = "中" * 141
        with self.assertRaises(AmbiguousDelivery):
            api.create({"text": text}, DUE, NOW)
        self.assertEqual(len(http.mutations()), 1)
        self.assertEqual(http.mutations()[0]["variables"]["input"]["text"], text)


class OfflineHTTP:
    offline = True

    def json(self, *args, **kwargs):
        raise AssertionError("Pipeline fixture attempted external network")


class LiveLengthFixtureBuffer(FixtureBuffer):
    """Offline snapshots isolate the pre-claim live capability check and real payload code."""

    def __init__(self, api):
        super().__init__()
        self.api = api
        self.channel = api.channel

    def ensure_platform_length(self, text, now):
        self.api.ensure_platform_length(text, now)

    def create(self, post, due, now):
        remote = self.api.create(post, due, now)
        self.create_calls += 1
        self.remote.append(remote)
        return remote


class PipelineLongPostTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database("sqlite:///" + self.temp.name + "/pipeline.sqlite", initialize=True)
        self.db.set_paused(False, "fixture", NOW)
        self.cfg = load()
        self.cfg["editorial"]["max_weighted_length"] = None
        self.cfg["schedule"]["max_per_run"] = 1
        self.cfg["sources"] = []
        self.collector, self.ai = FixtureCollector(), FixtureAI()

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def pipeline(self, responses):
        http = StubHTTP(responses)
        api = Buffer("fixture-key", "organization", "channel", http, self.db, self.cfg)
        publisher = LiveLengthFixtureBuffer(api)
        pipeline = Pipeline(self.cfg, self.db, self.collector, self.ai, publisher, OfflineHTTP())
        return pipeline, publisher, http

    def seed(self, pipeline, text, *, status="ready"):
        identifier = str(uuid.uuid4())
        post = {
            "id": identifier,
            "topic_id": digest(identifier),
            "topic_label": "Synthetic reader-focused product commentary " + identifier,
            "text": text,
            "text_hash": digest(normalize(text)),
            "evidence_json": json.dumps({"policy_hash": pipeline.policy_hash()}),
            "quality_score": 95,
            "value_score": 90,
            "generated_at": iso(NOW),
            "expires_at": iso(NOW + timedelta(hours=18)),
            "status": status,
            "run_id": "fixture",
            "updated_at": iso(NOW),
            "news_ids": [],
        }
        self.assertTrue(self.db.add_post(post, NOW))
        if status == "published":
            self.db.update_post(identifier, NOW, published_at=iso(NOW - timedelta(hours=1)))
        return self.db.one("SELECT * FROM posts WHERE id=?", (identifier,))

    def assert_retained(self, identifier, text):
        post = self.db.one("SELECT * FROM posts WHERE id=?", (identifier,))
        self.assertEqual(post["status"], "ready")
        self.assertEqual(post["text"], text)
        self.assertIsNone(post["buffer_id"])
        self.assertIsNone(post["due_at"])
        self.assertIsNone(post["submitted_at"])
        self.assertFalse(self.db.paused()["paused"])
        return post

    def blocked_pipeline(self, response):
        text = "我更在意这个变化对日常使用意味着什么。\n\n" + "完整的观点和必要背景。" * 50
        pipeline, publisher, http = self.pipeline([response])
        post = self.seed(pipeline, text)
        published = self.seed(pipeline, "这是一条此前已公开发布、必须保持原样的历史记录。", status="published")
        with patch.object(self.db, "claim", wraps=self.db.claim) as claim:
            report = pipeline.run(NOW)
        self.assertEqual(report["submitted"], 0)
        self.assertEqual(report["platform_length_blocked"], 1)
        self.assertEqual(claim.call_count, 0)
        retained = self.assert_retained(post["id"], text)
        self.assertIn("full draft retained", retained["error"])
        self.assertEqual(publisher.create_calls, 0)
        self.assertEqual(http.mutations(), [])
        self.assertEqual(self.ai.calls, 0)
        self.assertEqual(self.db.one("SELECT * FROM posts WHERE id=?", (published["id"],)), published)

    def test_free_long_draft_stays_ready_without_claim_or_publication(self):
        self.blocked_pipeline(channel_response("Free"))

    def test_unknown_subscription_keeps_full_draft_and_published_history(self):
        self.blocked_pipeline(channel_response(None))

    def test_read_only_capability_failure_keeps_ready_without_claim_or_mutation(self):
        text = "我关注的是具体改变。" * 50
        pipeline, publisher, http = self.pipeline([RemoteError("fixture read failure", status=503)])
        post = self.seed(pipeline, text)
        with patch.object(self.db, "claim", wraps=self.db.claim) as claim:
            report = pipeline.run(NOW)
        self.assertEqual(report["status"], "deferred")
        self.assertEqual(claim.call_count, 0)
        self.assert_retained(post["id"], text)
        self.assertEqual(len(http.calls), 1)
        self.assertEqual(http.mutations(), [])
        self.assertEqual(publisher.create_calls, 0)

    def test_premium_pipeline_submits_full_long_text_once(self):
        text = "我更在意产品改变之后，使用者实际得到了什么。\n\n" + "这段评论保留具体观点与必要背景。" * 50

        def accept(payload):
            from xautoposter.util import parse_date

            request = payload["variables"]["input"]
            return creation_response(request["text"], parse_date(request["dueAt"]))

        pipeline, publisher, http = self.pipeline([channel_response(), accept])
        post = self.seed(pipeline, text)
        published = self.seed(pipeline, "既有发布历史保持不变。", status="published")
        with patch.object(self.db, "claim", wraps=self.db.claim) as claim:
            report = pipeline.run(NOW)
        self.assertEqual(report["submitted"], 1)
        self.assertEqual(claim.call_count, 1)
        queued = self.db.one("SELECT * FROM posts WHERE id=?", (post["id"],))
        self.assertEqual(queued["status"], "queued")
        self.assertEqual(queued["text"], text)
        self.assertEqual(len(http.mutations()), 1)
        self.assertEqual(http.mutations()[0]["variables"]["input"]["text"], text)
        self.assertEqual(publisher.create_calls, 1)
        self.assertFalse(self.db.paused()["paused"])
        self.assertEqual(self.db.one("SELECT * FROM posts WHERE id=?", (published["id"],)), published)
        repeated = pipeline.run(NOW)
        self.assertEqual(repeated["status"], "duplicate_task_skipped")
        self.assertEqual(len(http.mutations()), 1)
        self.assertEqual(publisher.create_calls, 1)

    def test_gate_rejection_during_create_restores_ready_and_clears_claim(self):
        text = "我更看重工具能否解决实际的问题。" * 50
        pipeline, publisher, http = self.pipeline([channel_response()])
        post = self.seed(pipeline, text)
        with patch.object(publisher, "create", side_effect=PlatformLengthRejected(1000, 280)):
            with patch.object(self.db, "claim", wraps=self.db.claim) as claim:
                report = pipeline.run(NOW)
        self.assertEqual(claim.call_count, 1)
        self.assertEqual(report["submitted"], 0)
        self.assertEqual(report["platform_length_blocked"], 1)
        self.assert_retained(post["id"], text)
        self.assertEqual(http.mutations(), [])

    def test_unlimited_editorial_length_retains_multi_source_argument(self):
        news = news_fixtures(NOW, count=3)
        body = "我更重视这些公开资料给读者带来的判断空间。\n\n" + "必要的上下文应该保留下来，而不是为了凑短帖删掉理由。" * 50
        draft = {
            "key": "fixture-comparison",
            "body": body,
            "claims": [
                {"source_id": item["id"], "statement": item["summary"], "quote": item["summary"]}
                for item in news
            ],
        }
        qualified, reason = draft_check(draft, {"news": news}, self.cfg, [])
        self.assertIsNone(reason)
        self.assertEqual(qualified["body"], body)
        self.assertGreater(weighted_length(qualified["text"]), 280)
        self.assertEqual(len(qualified["claims"]), 3)
        for item in news:
            self.assertIn("\n" + item["url"], qualified["text"])


if __name__ == "__main__":
    unittest.main()
