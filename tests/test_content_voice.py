"""Voice variation gets prior posts without replacing current source evidence."""

import copy
import json
import unittest
from unittest.mock import patch

import test_news_preview as preview_fixtures
from test_history_context import history
from test_system import Base, NOW, StubHTTP
from xautoposter.ai import BudgetExceeded, InputLimitExceeded, OpenAI
from xautoposter.config import load
from xautoposter.database import Database
from xautoposter.demo import FixtureAI, news_fixtures
from xautoposter.quality import eligible_clusters


def compose_response(posts):
    return {
        "status": "completed",
        "usage": {
            "input_tokens": 1000,
            "output_tokens": 120,
            "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
        },
        "output": [{"type": "message", "content": [{
            "type": "output_text", "text": json.dumps({"posts": posts}),
        }]}],
    }


class PipelineVoiceTests(Base):
    def setUp(self):
        super().setUp()
        self.db.close()
        self.db = Database("sqlite:///:memory:", initialize=True)
        self.pipeline.db = self.db

    def test_writing_upgrade_recomposes_an_old_draft_in_the_existing_three_stages(self):
        with patch("xautoposter.pipeline.WRITING_VERSION", "fixture-writer-old"):
            old_hash = self.pipeline.content_config_hash()
            with patch.object(self.ai, "audit", side_effect=BudgetExceeded("fixture budget")):
                with self.assertRaises(BudgetExceeded):
                    self.pipeline.generate(NOW, "old-writer", 2, {"generated": 0})
                old_job = self.db.content_job(old_hash, NOW)
                self.assertEqual(old_job["status"], "drafted")
                # Retrying the same writer still resumes its durable draft.
                with (patch.object(self.ai, "rank", wraps=self.ai.rank) as rank,
                      patch.object(self.ai, "compose", wraps=self.ai.compose) as compose):
                    with self.assertRaises(BudgetExceeded):
                        self.pipeline.generate(NOW, "same-writer", 2, {"generated": 0})
                rank.assert_not_called()
                compose.assert_not_called()

        stats = {"generated": 0}
        with (patch("xautoposter.pipeline.WRITING_VERSION", "fixture-writer-new"),
              patch.object(self.ai, "rank", wraps=self.ai.rank) as rank,
              patch.object(self.ai, "compose", wraps=self.ai.compose) as compose,
              patch.object(self.ai, "audit", wraps=self.ai.audit) as audit):
            self.pipeline.generate(NOW, "new-writer", 2, stats)
        rank.assert_called_once()
        compose.assert_called_once()
        audit.assert_called_once()
        self.assertEqual(self.db.one("SELECT status FROM content_jobs WHERE id=?",
                                     (old_job["id"],))["status"], "discarded")
        self.assertNotIn("resumed_content_stage", stats)
        self.assertEqual(stats["generated"], 2)
        self.assertTrue(all(post["run_id"] == "new-writer" for post in self.db.posts(["ready"])))
        self.assertEqual(self.buffer.create_calls, 0)

    def test_writing_upgrade_preserves_ready_and_queued_approvals(self):
        with patch("xautoposter.pipeline.WRITING_VERSION", "fixture-writer-old"):
            old_hash, old_policy = self.pipeline.content_config_hash(), self.pipeline.policy_hash()
            self.seed("approved-ready")
            queued = self.seed("approved-queued")
            self.db.update_post(queued["id"], NOW, status="queued", buffer_id="fixture-buffer-post")
            originals = self.db.posts(["ready", "queued"])

        with patch("xautoposter.pipeline.WRITING_VERSION", "fixture-writer-new"):
            self.assertNotEqual(self.pipeline.content_config_hash(), old_hash)
            self.assertEqual(self.pipeline.policy_hash(), old_policy)
            self.db.content_job(self.pipeline.content_config_hash(), NOW)
            for original in originals:
                self.assertIsNone(self.pipeline.post_policy_reason(original, NOW))
            self.assertEqual(self.db.posts(["ready", "queued"]), originals)
        self.assertEqual(self.ai.calls, 0)
        self.assertEqual(self.buffer.create_calls, 0)

    def test_generation_passes_same_full_history_through_all_three_stages(self):
        prior = self.seed("previous-unrelated-story")
        prior_text = "先说个小细节。" + "此前内容里的具体观察。" * 1000 + "说到这里就够了。"
        self.db.execute("UPDATE posts SET text=?,status='published' WHERE id=?",
                        (prior_text, prior["id"]))
        original = self.db.one("SELECT * FROM posts WHERE id=?", (prior["id"],))
        expected = [{"topic_id": original["topic_id"], "topic_label": original.get("topic_label", ""),
                     "text": prior_text}]
        with (patch.object(self.ai, "rank", wraps=self.ai.rank) as rank,
              patch.object(self.ai, "compose", wraps=self.ai.compose) as compose,
              patch.object(self.ai, "audit", wraps=self.ai.audit) as audit):
            self.pipeline.generate(NOW, "voice-history-fixture", 2, {"generated": 0})
        rank.assert_called_once()
        compose.assert_called_once()
        audit.assert_called_once()
        self.assertEqual(rank.call_args.args[1], expected)
        self.assertEqual(compose.call_args.args[2], expected)
        self.assertEqual(audit.call_args.args[1], expected)
        self.assertEqual(self.ai.calls, 3)
        self.assertEqual(len(self.db.posts(["ready"])), 2)
        self.assertEqual(self.buffer.create_calls, 0)
        self.assertEqual(self.db.one("SELECT * FROM posts WHERE id=?", (prior["id"],)), original)


class ComposeVoicePayloadTests(unittest.TestCase):
    def setUp(self):
        self.cfg = load()
        self.cfg["ai"]["budget_limits_enabled"] = False
        self.db = Database("sqlite:///:memory:", initialize=True)
        self.addCleanup(self.db.close)
        news = news_fixtures(NOW, count=1)
        fixture = FixtureAI()
        self.clusters = eligible_clusters(fixture.rank(news, [], NOW), news, self.cfg, [])
        self.posts = fixture.compose(self.clusters, NOW)

    def send(self, recent=None, *, omit_recent=False):
        http = StubHTTP([compose_response(self.posts)])
        client = OpenAI("unissued-voice-fixture", http, self.db, self.cfg)
        output = (client.compose(self.clusters, NOW) if omit_recent
                  else client.compose(self.clusters, NOW, recent))
        self.assertEqual(output, self.posts)
        self.assertEqual(len(http.calls), 1)
        self.assertEqual(self.db.api_total("openai", NOW)["calls"], 1)
        payload = http.calls[0][1]["payload"]
        measured = len(json.dumps(payload, ensure_ascii=False).encode()) + 1024
        self.assertLessEqual(measured, self.cfg["ai"]["max_input_tokens_bound"])
        self.assertEqual(client.request_budgets[-1]["input_tokens_upper_bound"], measured)
        return json.loads(payload["input"][0]["content"])

    def test_compose_prompt_cuts_redundant_endings_without_losing_caveats(self):
        ai = OpenAI(None, None, None, self.cfg)
        with patch.object(ai, "call", return_value={"posts": []}) as call:
            self.assertEqual(ai.compose([], NOW), [])
        prompt = call.call_args.args[1]
        self.assertIn("Compare the opening and ending", prompt)
        self.assertIn("remove the ending", prompt)
        self.assertIn("story-specific observation", prompt)
        self.assertIn("Do not delete a necessary fact, caveat or", prompt)

    def test_legacy_compose_call_uses_empty_history_with_one_request(self):
        sent = self.send(omit_recent=True)
        self.assertEqual(sent["recent_posts"], [])
        self.assertEqual(sent["clusters"], self.clusters)

    def test_short_history_is_separate_from_unchanged_current_evidence(self):
        recent = [{"topic_id": "old-unrelated-event", "topic_label": "此前的一次评论",
                   "text": "我上次用过这个开头。结尾也别再照搬。"}]
        original_clusters, original_recent = copy.deepcopy(self.clusters), copy.deepcopy(recent)
        sent = self.send(recent)
        self.assertEqual(sent["recent_posts"], original_recent)
        self.assertEqual(sent["clusters"], original_clusters)
        self.assertNotIn("recent_posts_context", sent)
        self.assertEqual(self.clusters, original_clusters)
        self.assertEqual(recent, original_recent)

    def test_long_history_fits_one_request_preserving_source_and_returned_draft(self):
        self.cfg["ai"]["max_input_tokens_bound"] = 50000
        self.clusters[0]["news"][0]["summary"] = "当前来源的完整证据，不得改写或裁剪。" * 300
        self.posts[0]["body"] = "这份返回的完整草稿应保持原样。" * 300
        recent = history()
        original_clusters, original_recent = copy.deepcopy(self.clusters), copy.deepcopy(recent)
        sent = self.send(recent)
        self.assertEqual(sent["clusters"], original_clusters)
        kept = sent["recent_posts"]
        self.assertGreater(len(kept), 0)
        self.assertEqual(len(kept) + sent["recent_posts_context"]["omitted_records"], len(recent))
        self.assertEqual(sent["recent_posts_context"]["use"],
                         "prior_post_comparison_only_not_source_evidence")
        for before, excerpt in zip(original_recent, kept):
            self.assertEqual(excerpt["topic_id"], before["topic_id"])
            self.assertEqual(excerpt["topic_label"], before["topic_label"])
            self.assertTrue(excerpt["text_is_excerpt"])
            self.assertTrue(excerpt["text"].startswith(before["text"][:8]))
            self.assertTrue(excerpt["text"].endswith(before["text"][-8:]))
        self.assertEqual(self.clusters, original_clusters)
        self.assertEqual(recent, original_recent)

    def test_oversized_current_evidence_cannot_be_replaced_by_history(self):
        self.clusters[0]["news"][0]["summary"] = "当前来源证据。" * 20000
        recent = history()
        original_clusters, original_recent = copy.deepcopy(self.clusters), copy.deepcopy(recent)
        http = StubHTTP([])
        with self.assertRaises(InputLimitExceeded):
            OpenAI("unissued-voice-fixture", http, self.db, self.cfg).compose(
                self.clusters, NOW, recent)
        self.assertEqual(http.calls, [])
        self.assertEqual(self.db.api_total("openai", NOW)["calls"], 0)
        self.assertEqual(self.clusters, original_clusters)
        self.assertEqual(recent, original_recent)


class PreviewVoiceTests(unittest.TestCase):
    def test_previous_preview_text_reaches_compose_without_extra_ai_stage(self):
        fixture = preview_fixtures.NewsPreviewTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        first = fixture.run_sample()
        self.assertEqual(first["status"], "completed", first)
        self.assertEqual(first["qualified_posts"], 1)
        ai = preview_fixtures.NewsAI(
            rank_label="GitHub followup export scope",
            body="GitHub 的文档服务现在支持数据导出。迁移工具前，我会先看这个按钮：界面能重新熟悉，旧资料搬不走才麻烦。")
        result = fixture.run_sample(
            source=preview_fixtures.PublicRSS(preview_fixtures.feed(
                suffix="-updated", title="GitHub export update")), ai=ai)
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["billable_requests_attempted"], 3)
        stages = {}
        for _, arguments in ai.calls:
            if "payload" in arguments:
                payload = arguments["payload"]
                stages[payload["text"]["format"]["name"]] = json.loads(payload["input"][0]["content"])
        self.assertEqual(set(stages), {"rank", "compose", "audit"})
        prior = first["preview_posts"][0]
        expected = [{"topic_id": prior["topic_id"], "topic_label": prior["topic"], "text": prior["text"]}]
        for stage in stages.values():
            self.assertEqual(stage["recent_posts"], expected)
        self.assertEqual(stages["compose"]["clusters"][0]["news"][0]["url"],
                         "https://github.blog/changelog/export-updated")
        self.assertFalse(result["production_database_accessed"])
        self.assertFalse(result["buffer_accessed"])
        self.assertEqual(result["public_posts_created"], 0)
