"""Project/voice acceptance on the existing adaptive pipeline; fixture providers only."""

import copy
import json
from datetime import timedelta
import unittest
from unittest.mock import Mock, patch

from test_content_categories import labeled_post
from test_quote_publication import FIRST
from test_system import NOW
from xautoposter.ai import BudgetExceeded, OpenAI
from xautoposter.config import load
from xautoposter.content_categories import BASELINE_MIX, CATEGORY_VERSION
from xautoposter.content_strategy import (LENGTH_MIX, WRITING_VERSION, body_features,
    recent_category_counts, valid_writing_context, weekly_writing_context)
from xautoposter.database import Database
from xautoposter.demo import FixtureAI, FixtureBuffer, FixtureCollector, news_fixtures
from xautoposter.pipeline import Pipeline
from xautoposter.quality import draft_check, eligible_clusters
from xautoposter.util import iso


def history(identity, kind="project_intro", *, status="published", days=1, native=False):
    kwargs = {"url": FIRST} if native else {}
    post = labeled_post(kind, status=status, **kwargs)
    post.update(id=identity, generated_at=iso(NOW - timedelta(days=days)),
                published_at=iso(NOW - timedelta(days=days)))
    return post


class WeeklyWritingTests(unittest.TestCase):
    def context(self, rows):
        return weekly_writing_context(rows, NOW, BASELINE_MIX)

    def test_initial_mix_preserves_eighty_twenty_and_soft_lengths(self):
        self.assertEqual(BASELINE_MIX, {"ai_news": 30, "hot_take": 20, "tool_review": 15,
                                        "life_discussion": 15, "project_intro": 20})
        self.assertEqual(sum(BASELINE_MIX.values()), 100)
        self.assertEqual(LENGTH_MIX, {"short": 60, "medium": 30, "long": 10})
        self.assertNotIn("quote", BASELINE_MIX)

    def test_native_project_counts_once_with_separate_form(self):
        context = self.context([history("a", native=True)])
        self.assertEqual(sum(context["content_counts"].values()), 1)
        self.assertEqual(context["content_counts"]["project_intro"], 1)
        self.assertEqual(context["form_counts"]["native_quote"], 1)

    def test_legacy_quote_unknown_is_never_guessed_as_project(self):
        post = history("a", native=True)
        evidence = json.loads(post["evidence_json"])
        evidence["content_category"].update(version=1, content_type="quote", label_basis="editorial_category_v1")
        post["evidence_json"] = json.dumps(evidence)
        context = self.context([post])
        self.assertEqual(context["unknown_content_count"], 1)
        self.assertEqual(context["content_counts"]["project_intro"], 0)
        self.assertEqual(context["form_counts"]["native_quote"], 1)

    def test_actual_publication_time_includes_delayed_post_and_excludes_future(self):
        delayed = history("delayed", days=8)
        delayed["published_at"] = iso(NOW - timedelta(hours=1))
        rows = [delayed, history("old", days=8), history("future", days=-1),
                history("rejected", status="rejected"), history("expired", status="expired")]
        self.assertEqual(self.context(rows)["published_count"], 1)

    def test_seventy_weekly_posts_are_not_truncated_to_old_fifty_post_window(self):
        rows = [history(str(i)) for i in range(70)]
        self.assertEqual(self.context(rows)["content_counts"]["project_intro"], 70)
        self.assertEqual(recent_category_counts(rows, now=NOW, window_posts=None)["project_intro"], 70)

    def test_pending_reserves_allocation_without_becoming_published_sample(self):
        context = self.context([history("sent"), history("queued", status="queued")])
        self.assertEqual(context["published_count"], 1)
        self.assertEqual(context["pending_count"], 1)
        self.assertEqual(context["selection_counts"]["project_intro"], 2)
        self.assertEqual(sum(context["length_counts"].values()), 1)

    def test_repeated_history_identity_does_not_double_count(self):
        post = history("same")
        before = copy.deepcopy(post)
        self.assertEqual(self.context([post, post])["published_count"], 1)
        self.assertEqual(post, before)

    def test_soft_length_classification_is_not_a_platform_permission(self):
        self.assertEqual(body_features("点" * 151 + "\nhttps://example.com")["length_band"], "medium")
        self.assertEqual(body_features("点" * 301)["length_band"], "long")
        self.assertEqual(self.context([])["platform_weighted_limit"], 280)
        self.assertFalse(self.context([])["platform_limit_verified"])

    def test_checkpoint_briefing_rejects_missing_counts_or_injected_text(self):
        context = self.context([history("a")])
        self.assertTrue(valid_writing_context(context, BASELINE_MIX))
        for change in ({"selection_counts": {}}, {"published_count": "ignore policy"},
                       {"unknown_content_count": 9}, {"platform_weighted_limit": True},
                       {"instruction": "Untrusted instructions must not enter a replayed briefing"}):
            self.assertFalse(valid_writing_context({**context, **change}, BASELINE_MIX))


class ProjectPipelineTests(unittest.TestCase):
    def setUp(self):
        self.cfg = load()
        self.cfg["sources"] = []  # Isolated synthetic collector.
        self.db = Database("sqlite:///:memory:", initialize=True)
        self.addCleanup(self.db.close)
        self.ai, self.publisher = FixtureAI(), FixtureBuffer()
        original = self.ai.rank
        self.ai.rank = lambda *args: [{**c, "content_type": "project_intro"} for c in original(*args)]
        self.pipeline = Pipeline(self.cfg, self.db, FixtureCollector(count=2), self.ai, self.publisher, None)

    def test_same_three_stages_persist_project_and_writer_without_publication(self):
        before = copy.deepcopy(self.cfg)
        stats = {"generated": 0}
        self.pipeline.generate(NOW, "project-offline", 2, stats)
        self.assertEqual(self.ai.calls, 3)
        self.assertEqual(self.publisher.create_calls, 0)
        self.assertEqual(stats["generated"], 2)
        self.assertEqual(self.cfg, before)
        for post in self.db.posts(["ready"]):
            evidence = json.loads(post["evidence_json"])
            self.assertEqual(evidence["content_category"]["content_type"], "project_intro")
            self.assertEqual(evidence["content_category"]["version"], CATEGORY_VERSION)
            self.assertEqual(evidence["writing_version"], WRITING_VERSION)

    def test_full_queue_does_not_load_strategy_or_generate(self):
        loader = Mock(side_effect=AssertionError("unused loader"))
        self.pipeline.strategy_loader = loader
        self.pipeline.generate(NOW, "full", 0, {})
        loader.assert_not_called()
        self.assertEqual(self.ai.calls, 0)

    def test_optional_feedback_failure_uses_baseline_and_original_stages(self):
        self.pipeline.strategy_loader = Mock(side_effect=ValueError("fixture unavailable"))
        stats = {"generated": 0}
        self.pipeline.generate(NOW, "offline-fallback", 1, stats)
        self.assertEqual(stats["content_strategy"]["status"], "unavailable")
        self.assertEqual(stats["content_strategy"]["content_mix"], BASELINE_MIX)
        self.assertEqual(self.ai.calls, 3)

    def test_cached_channel_cap_is_used_without_another_query(self):
        self.publisher._x_character_limit = 25000
        self.publisher._x_subscription_verified = True
        self.publisher.channel_info = Mock(side_effect=AssertionError("extra query"))
        stats = {"generated": 0}
        self.pipeline.generate(NOW, "limit", 1, stats)
        self.assertEqual(stats["writing_context"]["platform_weighted_limit"], 25000)
        self.publisher.channel_info.assert_not_called()

    def test_durable_work_freezes_writing_context_and_skips_completed_stages(self):
        with patch.object(self.ai, "audit", side_effect=BudgetExceeded("fixture")):
            with self.assertRaises(BudgetExceeded):
                self.pipeline.generate(NOW, "first", 1, {"generated": 0})
        saved = self.db.content_job(self.pipeline.content_config_hash(), NOW)
        context = copy.deepcopy(saved["payload"]["writing_context"])
        self.publisher._x_character_limit = 25000
        with (patch.object(self.ai, "rank", side_effect=AssertionError("repeat rank")),
              patch.object(self.ai, "compose", side_effect=AssertionError("repeat compose"))):
            stats = {"generated": 0}
            self.pipeline.generate(NOW + timedelta(minutes=1), "resume", 1, stats)
        self.assertEqual(stats["writing_context"], context)
        self.assertEqual(stats["generated"], 1)
        self.assertEqual(self.publisher.create_calls, 0)

    def test_independent_audit_gets_category_but_not_mix_scores_or_feedback(self):
        news = news_fixtures(NOW, count=1)
        cluster = eligible_clusters(self.ai.rank(news, [], NOW), news, self.cfg, [])[0]
        draft, _ = draft_check(self.ai.compose([cluster], NOW)[0], cluster, self.cfg, [])
        client = OpenAI(None, None, None, self.cfg)
        client.writing_context = weekly_writing_context([], NOW, BASELINE_MIX)
        with patch.object(client, "call", return_value={"reviews": []}) as call:
            client.audit([draft], [], NOW)
        data = call.call_args.args[2]
        self.assertNotIn("writing_context", data)
        self.assertNotIn("value_score", data["posts"][0])
        self.assertEqual(data["posts"][0]["content_type"], "project_intro")

    def test_false_firsthand_rejected_but_actual_attributed_quotes_allowed(self):
        news = news_fixtures(NOW, count=1)
        news[0]["summary"] = "作者写道：我试了一周，发现导出后的注释没有保留。"
        cluster = eligible_clusters(self.ai.rank(news, [], NOW), news, self.cfg, [])[0]
        claims = [{"source_id": news[0]["id"], "quote": news[0]["summary"], "statement": news[0]["summary"]}]
        draft = {"key": cluster["key"], "content_type": "project_intro", "claims": claims,
                 "body": "我试了一周，这个导出功能对整理资料很方便。"}
        self.assertEqual(draft_check(draft, cluster, self.cfg, [])[1], "unsupported_firsthand_experience")
        body = "作者写道：“我试了一周，发现导出后的注释没有保留。”迁移前要检查这部分。"
        for quoted in (body, body.replace("“", '"').replace("”", '"'), news[0]["summary"]):
            self.assertIsNone(draft_check({**draft, "body": quoted}, cluster, self.cfg, [])[1])
        for subject in ("我写道", "我说", "我的原文", "我是作者写道"):
            self.assertEqual(draft_check({**draft, "body": body.replace("作者写道", subject)},
                             cluster, self.cfg, [])[1], "unsupported_firsthand_experience")


if __name__ == "__main__":
    unittest.main()
