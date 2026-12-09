"""Regression tests for the zero-output editorial selection pipeline.

All model and Buffer calls here use local fixtures: no external network,
production database or actual publishing. Existing trust/audit gates remain.
"""
import json
from datetime import timedelta

from test_system import Base, NOW
from xautoposter.demo import news_fixtures
from xautoposter.quality import eligible_clusters


def topic(items, *, value=90):
    return {
        "key": "fixture-specific-topic",
        "label": "Fixture specific event",
        "news_ids": [n["id"] for n in items],
        "value_score": value,
        "relevant": True,
        "timely": True,
        "reliable": True,
    }


def as_secondary(items, publisher="secondary-news"):
    for row in items:
        row["primary_source"] = 0
        row["trust"] = 0.8
        row["publisher"] = publisher
    return items


class EditorialZeroOutputTests(Base):
    def test_configured_threshold_scores_reach_mock_publishing(self):
        value = self.cfg["editorial"]["min_value_score"]
        quality = self.cfg["editorial"]["min_quality_score"]
        self.collector.collect = lambda now: news_fixtures(now, count=1)
        self.ai.rank = lambda rows, recent, now: [topic(rows, value=value)]
        audit = self.ai.audit
        self.ai.audit = lambda drafts, recent, now: [
            {**review, "quality_score": quality} for review in audit(drafts, recent, now)
        ]
        outcome = self.pipeline.run(NOW)
        self.assertEqual(outcome["selected_topics"], 1)
        self.assertEqual(outcome["audit_approved"], 1)
        self.assertEqual(outcome["submitted"], 1)
        [post] = self.db.posts(["queued"])
        self.assertEqual((post["value_score"], post["quality_score"]), (value, quality))

    def test_audit_below_configured_threshold_remains_rejected(self):
        self.collector.collect = lambda now: news_fixtures(now, count=1)
        self.ai.rank = lambda rows, recent, now: [
            topic(rows, value=self.cfg["editorial"]["min_value_score"])
        ]
        audit = self.ai.audit
        self.ai.audit = lambda drafts, recent, now: [
            {**review, "quality_score": self.cfg["editorial"]["min_quality_score"] - 1}
            for review in audit(drafts, recent, now)
        ]
        outcome = self.pipeline.run(NOW)
        self.assertEqual(outcome["selected_topics"], 1)
        self.assertEqual(outcome["submitted"], 0)
        self.assertEqual(outcome["audit_rejection_reasons"], {"quality_below_threshold": 1})

    def test_source_excerpt_at_threshold_reaches_mock_publishing_with_one_audit(self):
        self.collector.collect = lambda now: news_fixtures(now, count=1)
        rank, compose, audit = self.ai.rank, self.ai.compose, self.ai.audit
        self.ai.rank = lambda rows, recent, now: [
            {**cluster, "value_score": self.cfg["editorial"]["min_value_score"]}
            for cluster in rank(rows, recent, now)
        ]
        self.ai.compose = lambda clusters, now, recent=None: [
            {**draft, "body": draft["claims"][0]["quote"]}
            for draft in compose(clusters, now, recent)
        ]
        self.ai.audit = lambda drafts, recent, now: [
            {**review, "quality_score": self.cfg["editorial"]["min_quality_score"]}
            for review in audit(drafts, recent, now)
        ]
        outcome = self.pipeline.run(NOW)
        self.assertEqual(outcome["submitted"], 1)
        self.assertEqual(outcome["audit_approved"], 1)
        self.assertEqual(self.ai.calls, 3)
        [post] = self.db.posts(["queued"])
        self.assertTrue(post["text"].startswith("原文摘录（来源见链接）：\n"))
        self.assertIn(news_fixtures(NOW, count=1)[0]["url"], post["text"])
        self.assertEqual((post["value_score"], post["quality_score"]), (65, 70))

    def test_uncorroborated_secondary_is_kept_without_publishing(self):
        items = as_secondary(news_fixtures(NOW, count=1))
        self.collector.collect = lambda now: items
        outcome = self.pipeline.run(NOW)
        self.assertEqual(outcome["status"], "complete")
        self.assertEqual(outcome["editorial_outcome"], "no_eligible_topics")
        self.assertEqual(outcome["generated"], 0)
        self.assertEqual(outcome["submitted"], 0)
        self.assertEqual(outcome["ranking_rejection_reasons"],
                         {"secondary_evidence_unconfirmed": 1})
        self.assertEqual(outcome["corroboration_pending"], 1)
        self.assertEqual(outcome["rejected_news_evaluated"], 0)
        self.assertFalse(outcome.get("fallback_rank_attempted", False))
        state = self.db.one("SELECT evaluated_at,used FROM news WHERE id=?", (items[0]["id"],))
        self.assertIsNone(state["evaluated_at"])
        self.assertEqual(state["used"], 0)

    def test_later_independent_media_evidence_can_reopen_previously_rejected_topic(self):
        first = as_secondary(news_fixtures(NOW, batch=0, count=1), "Media A")
        second = as_secondary(news_fixtures(NOW, batch=1, count=1), "Media B")
        pending = [first[0]]
        self.collector.collect = lambda now: list(pending)
        count = []

        def controlled_rank(news, recent, now):
            count.append(len(news))
            return [topic(news)] if len(news) > 1 else [topic(first)]

        self.ai.rank = controlled_rank
        earlier = self.pipeline.run(NOW)
        self.assertEqual(earlier["submitted"], 0)
        self.assertIsNone(self.db.one(
            "SELECT evaluated_at FROM news WHERE id=?", (first[0]["id"],)
        )["evaluated_at"])
        pending[:] = second
        later = self.pipeline.run(NOW + timedelta(hours=6))
        self.assertEqual(later["status"], "complete")
        self.assertEqual(later["submitted"], 1)
        self.assertEqual(later["generated"], 1)
        self.assertEqual(later["editorial_outcome"], "generated")
        self.assertEqual(count, [1, 2])
        posted = self.db.posts(["queued"])
        self.assertEqual(len(posted), 1)
        evidence = json.loads(posted[0]["evidence_json"])
        self.assertEqual({n["publisher"] for n in evidence["news"]}, {"Media A", "Media B"})

    def test_fallback_reexamines_only_unused_trusted_primary_sources_once(self):
        weak, original = news_fixtures(NOW, count=2)
        as_secondary([weak])
        self.collector.collect = lambda now: [weak, original]
        seen = []

        def rank(news, recent, now):
            seen.append([n["id"] for n in news])
            return [topic([weak])] if len(seen) == 1 else [topic([original])]

        self.ai.rank = rank
        outcome = self.pipeline.run(NOW)
        self.assertEqual(len(seen), 2)
        # Existing database priority sorts primary/trusted news ahead of media;
        # the second call alone must contain the previously unranked original.
        self.assertEqual(set(seen[0]), {weak["id"], original["id"]})
        self.assertEqual(seen[1], [original["id"]])
        self.assertTrue(outcome["fallback_rank_attempted"])
        self.assertEqual(outcome["fallback_candidates"], 1)
        self.assertEqual(outcome["fallback_ranked_topics"], 1)
        self.assertEqual(outcome["ranked_topics"], 2)
        self.assertEqual(outcome["submitted"], 1)
        self.assertEqual(outcome["audit_approved"], 1)
        self.assertEqual(outcome["ranking_rejection_reasons"],
                         {"secondary_evidence_unconfirmed": 1})
        self.assertIsNone(self.db.one(
            "SELECT evaluated_at FROM news WHERE id=?", (weak["id"],)
        )["evaluated_at"])

    def test_explicit_low_value_rejection_is_final_without_threshold_change(self):
        before = (self.cfg["editorial"]["min_value_score"], self.cfg["editorial"]["min_quality_score"])
        [news] = news_fixtures(NOW, count=1)
        self.collector.collect = lambda now: [news]
        self.ai.rank = lambda rows, recent, now: [topic(rows, value=before[0] - 1)]
        outcome = self.pipeline.run(NOW)
        self.assertEqual(outcome["editorial_outcome"], "no_eligible_topics")
        self.assertEqual(outcome["ranking_rejection_reasons"],
                         {"value_below_threshold": 1})
        self.assertEqual(outcome["rejected_news_evaluated"], 1)
        self.assertEqual(outcome["corroboration_pending"], 0)
        self.assertNotIn("fallback_rank_attempted", outcome)
        self.assertIsNotNone(self.db.one(
            "SELECT evaluated_at FROM news WHERE id=?", (news["id"],)
        )["evaluated_at"])
        self.assertEqual((self.cfg["editorial"]["min_value_score"],
                          self.cfg["editorial"]["min_quality_score"]), before)

    def test_unranked_news_is_not_marked_as_evaluated(self):
        first, other = as_secondary(news_fixtures(NOW, count=2))
        self.collector.collect = lambda now: [first, other]
        self.ai.rank = lambda news, recent, now: [topic([first])]
        outcome = self.pipeline.run(NOW)
        self.assertEqual(outcome["ranked_topics"], 1)
        self.assertEqual(outcome["ranked_news_items"], 1)
        self.assertEqual(outcome["unranked_news_retained"], 1)
        self.assertEqual(outcome["corroboration_pending"], 1)
        self.assertEqual(outcome["rejected_news_evaluated"], 0)
        self.assertEqual(outcome["submitted"], 0)
        for row in (first, other):
            self.assertIsNone(self.db.one(
                "SELECT evaluated_at FROM news WHERE id=?", (row["id"],)
            )["evaluated_at"])

    def test_second_rank_empty_does_not_publish_or_consume_unranked_news(self):
        news = news_fixtures(NOW, count=3)
        as_secondary([news[0]])
        self.collector.collect = lambda now: news
        count = []

        def rank(rows, recent, now):
            count.append(len(rows))
            return []

        self.ai.rank = rank
        outcome = self.pipeline.run(NOW)
        self.assertEqual(count, [3, 2])
        self.assertTrue(outcome["fallback_rank_attempted"])
        self.assertEqual(outcome["fallback_candidates"], 2)
        self.assertEqual(outcome["selected_topics"], 0)
        self.assertEqual(outcome["submitted"], 0)
        self.assertEqual(outcome["rejected_news_evaluated"], 0)
        self.assertEqual(outcome["unranked_news_retained"], 3)
        self.assertEqual(self.db.one(
            "SELECT COUNT(*) AS n FROM news WHERE evaluated_at IS NOT NULL"
        )["n"], 0)

    def test_one_primary_source_is_not_reranked_with_identical_input(self):
        rows = news_fixtures(NOW, count=1)
        self.collector.collect = lambda now: rows
        seen = []
        self.ai.rank = lambda news, recent, now: seen.append(len(news)) or []
        result = self.pipeline.run(NOW)
        self.assertEqual(seen, [1])
        self.assertEqual(result["submitted"], 0)
        self.assertNotIn("fallback_rank_attempted", result)
        self.assertEqual(result["unranked_news_retained"], 1)

    def test_rejection_callback_never_returns_source_text(self):
        weak = as_secondary(news_fixtures(NOW, count=1))
        reasons = []
        valid = eligible_clusters([topic(weak)], weak, self.cfg, [],
                                  on_reject=lambda code, ids: reasons.append((code, ids)))
        self.assertEqual(valid, [])
        self.assertEqual(reasons, [("secondary_evidence_unconfirmed", (weak[0]["id"],))])


if __name__ == "__main__":
    import unittest
    unittest.main()
