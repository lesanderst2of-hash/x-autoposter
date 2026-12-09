"""Offline category allocation and checkpoint integration; no publishing APIs."""

import copy
import json
import unittest
from contextlib import closing
from unittest.mock import Mock, patch

from test_quote_publication import ARTICLE, FIRST, approved_post
from test_system import Base, NOW
from xautoposter.ai import COMPOSE, RANK, BudgetExceeded, validate_schema
from xautoposter.content_categories import (
    BASELINE_MIX,
    CATEGORY_VERSION,
    CONTENT_TYPES,
    category_metadata,
    post_category,
)
from xautoposter.content_strategy import recent_category_counts, select_for_mix
from xautoposter.demo import FixtureAI, news_fixtures
from xautoposter.database import Database
from xautoposter.publication import pin_publication, publication_for
from xautoposter.util import parse_date


def labeled_post(kind, *, url=ARTICLE, status="published", pinned=True):
    post = approved_post((url,))
    evidence = json.loads(post["evidence_json"])
    evidence["content_category"] = category_metadata(kind, publication_for(post))
    post["evidence_json"] = json.dumps(evidence)
    post["status"] = status
    return pin_publication(post) if pinned else post


class CategoryMetadataTests(unittest.TestCase):
    def test_native_card_does_not_replace_editorial_purpose(self):
        for kind in CONTENT_TYPES:
            with self.subTest(kind=kind):
                post = labeled_post(kind, url=FIRST)
                before = copy.deepcopy(post)
                metadata = post_category(post)
                self.assertEqual(metadata["content_type"], kind)
                self.assertTrue(metadata["native_quote"])
                self.assertEqual(post, before)

    def test_legacy_quote_purpose_is_unknown_even_with_actual_native_format(self):
        for url in (ARTICLE, FIRST):
            post = labeled_post("ai_news", url=url)
            evidence = json.loads(post["evidence_json"])
            evidence["content_category"].update(version=1, content_type="quote", label_basis="editorial_category_v1")
            post["evidence_json"] = json.dumps(evidence)
            metadata = post_category(post)
            self.assertEqual(metadata["content_type"], "other")
            self.assertEqual(metadata["native_quote"], url == FIRST)
            self.assertEqual(metadata["legacy_content_type"], "quote")
            self.assertTrue(metadata["legacy_category_unknown"])

    def test_reliable_v1_four_purposes_retain_their_meaning(self):
        for kind in CONTENT_TYPES[:-1]:
            with self.subTest(kind=kind):
                post = labeled_post(kind, url=FIRST)
                evidence = json.loads(post["evidence_json"])
                evidence["content_category"].update(version=1, label_basis="editorial_category_v1")
                post["evidence_json"] = json.dumps(evidence)
                result = post_category(post)
                self.assertEqual(result["content_type"], kind)
                self.assertEqual(result["label_basis"], "editorial_category_v1")
                self.assertTrue(result["native_quote"])
                evidence["content_category"]["label_basis"] = "format_heuristic_v1_not_manual_category"
                post["evidence_json"] = json.dumps(evidence)
                self.assertEqual(post_category(post)["content_type"], "other")

    def test_pinned_plain_link_never_counts_as_a_native_quote(self):
        post = labeled_post("quote", url=FIRST, pinned=False)
        evidence = json.loads(post["evidence_json"])
        evidence["publication"] = publication_for(post, legacy_if_unpinned=True)
        post["evidence_json"] = json.dumps(evidence)
        metadata = post_category(post)
        self.assertEqual(metadata["content_type"], "other")
        self.assertFalse(metadata["native_quote"])

    def test_old_questions_links_and_tool_shares_are_unclassified(self):
        for post in (approved_post((ARTICLE,), text="Which AI tool do you use?"),
                     pin_publication(approved_post())):
            with self.subTest(post=post["text"]):
                self.assertEqual(post_category(post)["content_type"], "other")
        for legacy in ("question", "tool_share", "other"):
            post = labeled_post("ai_news")
            evidence = json.loads(post["evidence_json"])
            evidence["content_category"]["content_type"] = legacy
            post["evidence_json"] = json.dumps(evidence)
            self.assertEqual(post_category(post)["content_type"], "other")

    def test_invalid_metadata_does_not_supply_a_classified_sample(self):
        for change in ({"version": True}, {"version": 3}, {"native_quote": "true"},
                       {"label_basis": "untrusted_source_text"}, {"content_type": "life"}):
            with self.subTest(change=change):
                post = labeled_post("life_discussion")
                evidence = json.loads(post["evidence_json"])
                evidence["content_category"].update(change)
                post["evidence_json"] = json.dumps(evidence)
                self.assertEqual(sum(recent_category_counts([post]).values()), 0)

    def test_new_ai_outputs_require_one_of_the_five_canonical_purposes(self):
        fixture = FixtureAI()
        ranked = fixture.rank(news_fixtures(NOW, count=1), [], NOW)
        validate_schema({"clusters": ranked}, RANK)
        for kind in CONTENT_TYPES:
            draft = {"key": "synthetic", "body": "Synthetic supported body",
                     "claims": [], "content_type": kind}
            validate_schema({"posts": [draft]}, COMPOSE)
        for bad in ("question", "quote", "tool_share", "other", "made_up", None, True):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_schema({"posts": [{"key": "synthetic", "body": "Synthetic body",
                                            "claims": [], "content_type": bad}]}, COMPOSE)


class CategoryAllocationTests(unittest.TestCase):
    def setUp(self):
        self.candidates = [{"key": str(index), "content_type": kind, "value_score": 90}
                           for index, kind in enumerate(CONTENT_TYPES)]

    def test_deficit_changes_choice_without_changing_quality_or_input(self):
        recent = [labeled_post("ai_news") for _ in range(15)]
        before = copy.deepcopy((self.candidates, recent))
        chosen = select_for_mix(self.candidates, 2, BASELINE_MIX, recent)
        self.assertEqual([row["content_type"] for row in chosen], ["hot_take", "project_intro"])
        self.assertEqual((self.candidates, recent), before)

    def test_missing_supply_does_not_invent_candidates_or_stall_available_news(self):
        news = [self.candidates[0]]
        selected = select_for_mix(news, 5, BASELINE_MIX,
                                  [labeled_post("ai_news") for _ in range(50)])
        self.assertEqual(selected, news)

    def test_only_labeled_recent_live_work_reserves_mix_slots(self):
        records = [labeled_post("ai_news", status=status, pinned=False)
                   for status in ("ready", "queued", "sending", "uncertain", "published",
                                  "expired", "rejected")]
        records += [approved_post((ARTICLE,), text="Unclassified question?")]
        counts = recent_category_counts(records)
        self.assertEqual(counts["ai_news"], 5)
        self.assertEqual(sum(counts.values()), 5)
        self.assertEqual(recent_category_counts(records, window_posts=2)["ai_news"], 2)

    def test_zero_limit_and_invalid_mix_keep_existing_bounded_behavior(self):
        self.assertEqual(select_for_mix(self.candidates, 0, BASELINE_MIX, []), [])
        for mix in (None, {}, {**BASELINE_MIX, "ai_news": True},
                    {**BASELINE_MIX, "ai_news": 21}):
            self.assertEqual(select_for_mix(self.candidates, 2, mix, []), self.candidates[:2])


class TypedFixtureAI(FixtureAI):
    """Invented category assignments for synthetic events only."""

    def rank(self, news, recent, now):
        ranked = super().rank(news, recent, now)
        for index, row in enumerate(ranked):
            row["content_type"] = CONTENT_TYPES[index % len(CONTENT_TYPES)]
        return ranked


class PipelineCategoryTests(Base):
    def setUp(self):
        super().setUp()
        self.ai = TypedFixtureAI()
        self.pipeline.ai = self.ai

    def strategy(self, kind, identifier="fixture-strategy"):
        return {"version": CATEGORY_VERSION, "id": identifier, "status": "active", "content_mix": {
            key: 40 if key == kind else 15 for key in CONTENT_TYPES}}

    def test_strategy_selects_existing_eligible_type_and_persists_evidence(self):
        decision = self.strategy("tool_review")
        self.pipeline.strategy_loader = Mock(return_value=decision)
        stats = {"generated": 0}
        with patch.object(self.ai, "compose", wraps=self.ai.compose) as compose:
            self.pipeline.generate(NOW, "category-fixture", 1, stats)
        self.assertEqual(self.ai.calls, 3)
        self.assertEqual(self.buffer.create_calls, 0)
        self.assertEqual(compose.call_args.args[0][0]["content_type"], "tool_review")
        self.assertNotIn("content_strategy", compose.call_args.args[0][0])
        post = self.db.posts(["ready"])[0]
        evidence = json.loads(post["evidence_json"])
        self.assertEqual(evidence["content_category"]["content_type"], "tool_review")
        self.assertFalse(evidence["content_category"]["native_quote"])
        self.assertEqual(evidence["content_strategy"]["id"], decision["id"])
        self.assertEqual(evidence["content_strategy"]["content_mix"], decision["content_mix"])
        self.assertEqual(stats["generated_by_content_type"], {"tool_review": 1})

    def test_real_v2_refresh_is_consumed_by_pipeline_and_pinned_without_extra_ai(self):
        from test_adaptive_strategy import ACCOUNT, report
        from xautoposter.adaptive_runtime import PublisherAnalyticsStore, latest_decision, strategy_loader

        store = PublisherAnalyticsStore(self.db)
        store.install_local()  # Explicitly offline fixture setup, never the loader.
        for row in report(NOW, boost={"ai_news": 5})["rankings"]:
            store.register(
                local_id=row["post_id"], account_id=ACCOUNT, text="Synthetic measured content fixture.",
                published_at=row["published_at"], now=NOW, x_id=row["x_id"], identity_basis="owner_csv",
                content_type=row["content_type"], label_basis="editorial_category_v2",
            )
            store.snapshot(row["post_id"], "csv", row["observed_at"], row["source_updated_at"],
                           row["metrics"], x_id=row["x_id"])
        self.pipeline.strategy_loader = strategy_loader({}, self.db, environ={"ANALYTICS_ACCOUNT_ID": ACCOUNT})
        stats = {"generated": 0}
        self.pipeline.generate(NOW, "real-v2-strategy-fixture", 1, stats)
        saved = latest_decision(store, ACCOUNT, NOW)["decision"]
        self.assertEqual(saved["version"], CATEGORY_VERSION)
        self.assertEqual(saved["status"], "adjusted")
        self.assertEqual(stats["content_strategy"]["id"], saved["id"])
        self.assertEqual(stats["content_strategy"]["content_mix"], saved["content_mix"])
        evidence = json.loads(self.db.posts(["ready"])[0]["evidence_json"])
        self.assertEqual(evidence["content_strategy"]["version"], CATEGORY_VERSION)
        self.assertEqual(evidence["content_strategy"]["id"], saved["id"])
        self.assertEqual(self.ai.calls, 3)
        self.assertEqual(self.buffer.create_calls, 0)
        self.assertEqual(store.rows("SELECT * FROM analytics_operations"), [])

    def test_underrepresented_type_cannot_bypass_source_quality_gate(self):
        self.pipeline.strategy_loader = Mock(return_value=self.strategy("tool_review"))
        original = self.ai.rank

        def weak_test(news, recent, now):
            ranked = original(news, recent, now)
            ranked[2]["value_score"] = 0
            return ranked

        self.ai.rank = weak_test
        stats = {"generated": 0}
        self.pipeline.generate(NOW, "quality-fixture", 1, stats)
        evidence = json.loads(self.db.posts(["ready"])[0]["evidence_json"])
        self.assertNotEqual(evidence["content_category"]["content_type"], "tool_review")
        self.assertEqual(stats["ranking_rejection_reasons"]["value_below_threshold"], 1)

    def test_selected_checkpoint_keeps_original_strategy_after_new_results(self):
        first = self.strategy("tool_review", "fixture-first")
        loader = Mock(return_value=first)
        self.pipeline.strategy_loader = loader
        with patch.object(self.ai, "compose", side_effect=BudgetExceeded("fixture budget")):
            with self.assertRaises(BudgetExceeded):
                self.pipeline.generate(NOW, "first-selection", 1, {"generated": 0})
        job = self.db.content_job(self.pipeline.content_config_hash(), NOW)
        self.assertEqual(job["status"], "selected")
        loader.return_value = self.strategy("ai_news", "fixture-second")
        stats = {"generated": 0}
        with patch.object(self.ai, "rank", wraps=self.ai.rank) as rank:
            self.pipeline.generate(NOW, "resumed-selection", 1, stats)
        rank.assert_not_called()
        loader.assert_called_once_with(NOW)
        self.assertEqual(stats["content_strategy"]["id"], "fixture-first")
        evidence = json.loads(self.db.posts(["ready"])[0]["evidence_json"])
        self.assertEqual(evidence["content_strategy"]["id"], "fixture-first")
        self.assertEqual(evidence["content_category"]["content_type"], "tool_review")

    def test_drafted_checkpoint_keeps_original_strategy_without_recomposing(self):
        self.pipeline.strategy_loader = Mock(return_value=self.strategy("life_discussion", "fixture-first"))
        with patch.object(self.ai, "audit", side_effect=BudgetExceeded("fixture budget")):
            with self.assertRaises(BudgetExceeded):
                self.pipeline.generate(NOW, "first-draft", 1, {"generated": 0})
        self.pipeline.strategy_loader.return_value = self.strategy("ai_news", "fixture-new")
        with (patch.object(self.ai, "rank", wraps=self.ai.rank) as rank,
              patch.object(self.ai, "compose", wraps=self.ai.compose) as compose):
            self.pipeline.generate(NOW, "resumed-draft", 1, {"generated": 0})
        rank.assert_not_called()
        compose.assert_not_called()
        evidence = json.loads(self.db.posts(["ready"])[0]["evidence_json"])
        self.assertEqual(evidence["content_strategy"]["id"], "fixture-first")

    def test_unavailable_analytics_preserves_publication_policy_and_three_stages(self):
        before = copy.deepcopy(self.cfg)
        policy = self.pipeline.policy_hash()
        self.pipeline.strategy_loader = Mock(side_effect=RuntimeError("sensitive provider response"))
        stats = {"generated": 0}
        self.pipeline.generate(NOW, "unavailable-fixture", 1, stats)
        self.assertEqual(stats["content_strategy"]["status"], "unavailable")
        self.assertEqual(stats["content_strategy"]["content_mix"], BASELINE_MIX)
        self.assertNotIn("sensitive", json.dumps(stats))
        self.assertEqual(self.pipeline.policy_hash(), policy)
        self.assertEqual(self.cfg, before)
        self.assertEqual(self.ai.calls, 3)

    def test_runtime_callback_is_sampled_once_inside_worker_lock(self):
        # Base.tearDown removes the database before unittest runs addCleanup.
        with closing(Database(self.db.url)) as second:

            def load_under_lock(now):
                with second.lock() as acquired:
                    self.assertFalse(acquired)
                return self.strategy("ai_news")

            loader = Mock(side_effect=load_under_lock)
            self.pipeline.strategy_loader = loader
            result = self.pipeline.run(NOW, "locked-strategy-fixture", dry_run=True)
            loader.assert_called_once_with(NOW)
            self.assertEqual(result["content_strategy"]["id"], "fixture-strategy")
            self.assertEqual(self.buffer.create_calls, 0)

    def test_strategy_stats_and_checkpoints_exclude_raw_reports(self):
        decision = self.strategy("ai_news")
        decision["categories"] = [{"text": "fixture raw performance text" * 10000}]
        decision["rankings"] = decision["categories"]
        self.pipeline.strategy_loader = Mock(return_value=decision)
        stats = {"generated": 0}
        self.pipeline.generate(NOW, "bounded-strategy-fixture", 1, stats)
        self.assertLess(len(json.dumps(stats["content_strategy"])), 1000)
        self.assertNotIn("fixture raw", json.dumps(stats))
        evidence = json.loads(self.db.posts(["ready"])[0]["evidence_json"])
        self.assertEqual(set(evidence["content_strategy"]), {"version", "id", "status", "content_mix"})

    def test_all_runtime_status_codes_preserve_a_valid_snapshot(self):
        for status in ("scope_mismatch", "collecting", "disabled", "analytics_unavailable",
                       "account_not_configured", "taxonomy_changed", "baseline_option_bounds_incompatible"):
            decision = {**self.strategy("ai_news"), "status": status}
            self.assertEqual(self.pipeline._strategy_snapshot(decision)["status"], status)
        for version in (True, "2", 1, 3):
            decision = {**self.strategy("ai_news"), "version": version}
            self.assertEqual(self.pipeline._strategy_snapshot(decision)["status"], "unavailable")

    def test_composer_cannot_replace_the_purpose_selected_for_allocation(self):
        self.pipeline.strategy_loader = Mock(return_value=self.strategy("tool_review"))
        original = self.ai.compose

        def changed_category(*args):
            return [{**draft, "content_type": "hot_take"} for draft in original(*args)]

        stats = {"generated": 0}
        with (patch.object(self.ai, "compose", side_effect=changed_category) as compose,
              patch.object(self.ai, "audit", wraps=self.ai.audit) as audit):
            self.pipeline.generate(NOW, "changed-category-fixture", 1, stats)
        compose.assert_called_once()
        audit.assert_not_called()
        self.assertEqual(self.ai.calls, 2)
        self.assertEqual(self.buffer.create_calls, 0)
        self.assertEqual(self.db.posts(["ready"]), [])
        self.assertEqual(stats["selected_topics"], 1)
        self.assertEqual(stats["drafts_returned"], 1)
        self.assertEqual(stats["drafts_accepted"], 0)
        self.assertEqual(stats["draft_rejection_reasons"], {"content_type_mismatch": 1})
        self.assertEqual(stats["editorial_outcome"], "draft_checks_rejected")

    def test_category_mismatch_does_not_discard_other_valid_drafts_or_retry(self):
        original = self.ai.compose

        def changed_first(*args):
            drafts = original(*args)
            drafts[0]["content_type"] = "quote"
            return drafts

        stats = {"generated": 0}
        with (patch.object(self.ai, "compose", side_effect=changed_first) as compose,
              patch.object(self.ai, "audit", wraps=self.ai.audit) as audit):
            self.pipeline.generate(NOW, "one-changed-category-fixture", 2, stats)
        compose.assert_called_once()
        audit.assert_called_once()
        self.assertEqual(len(audit.call_args.args[0]), 1)
        self.assertEqual(stats["selected_topics"], 2)
        self.assertEqual(stats["drafts_returned"], 2)
        self.assertEqual(stats["drafts_accepted"], 1)
        self.assertEqual(stats["reviews_returned"], 1)
        self.assertEqual(stats["audit_approved"], 1)
        self.assertEqual(stats["generated"], 1)
        self.assertEqual(stats["draft_rejection_reasons"], {"content_type_mismatch": 1})
        self.assertEqual(self.ai.calls, 3)

    def test_project_introduction_can_use_a_sourced_article_without_native_quote(self):
        self.pipeline.strategy_loader = Mock(return_value=self.strategy("project_intro"))
        stats = {"generated": 0}
        with patch.object(self.ai, "audit", wraps=self.ai.audit) as audit:
            self.pipeline.generate(NOW, "article-project-fixture", 1, stats)
        audit.assert_called_once()
        self.assertEqual(stats["generated"], 1)
        post = self.db.posts(["ready"])[0]
        metadata = json.loads(post["evidence_json"])["content_category"]
        self.assertEqual(metadata["content_type"], "project_intro")
        self.assertFalse(metadata["native_quote"])
        self.assertEqual(self.ai.calls, 3)
        self.assertEqual(self.buffer.create_calls, 0)

    def _assert_native_category_preserved(self, kind):
        original = self.collector.collect

        def native_sources(now):
            items = original(now)
            for index, item in enumerate(items):
                item["url"] = "https://x.com/fixture/status/" + str(1000 + index)
            return items

        self.collector.collect = native_sources
        self.pipeline.strategy_loader = Mock(return_value=self.strategy(kind))
        stats = {"generated": 0}
        self.pipeline.generate(NOW, "native-" + kind + "-fixture", 1, stats)
        self.assertEqual(self.ai.calls, 3)
        self.assertEqual(self.buffer.create_calls, 0)
        self.assertEqual(stats["generated"], 1)
        self.assertEqual(stats["generated_by_content_type"], {kind: 1})
        post = self.db.posts(["ready"])[0]
        metadata = json.loads(post["evidence_json"])["content_category"]
        self.assertEqual(metadata["content_type"], kind)
        self.assertTrue(metadata["native_quote"])
        self.assertIsNotNone(publication_for(post)["quote_id"])

    def test_project_introduction_keeps_its_purpose_with_a_verified_native_quote(self):
        self._assert_native_category_preserved("project_intro")

    def test_ai_news_keeps_its_selected_purpose_with_a_native_quote(self):
        self._assert_native_category_preserved("ai_news")

    def test_tool_review_keeps_its_selected_purpose_with_a_native_quote(self):
        self._assert_native_category_preserved("tool_review")

    def test_untyped_legacy_drafted_work_replays_without_rank_or_compose(self):
        with patch.object(self.ai, "audit", side_effect=BudgetExceeded("fixture budget")):
            with self.assertRaises(BudgetExceeded):
                self.pipeline.generate(NOW, "legacy-draft-fixture", 1, {"generated": 0})
        job = self.db.content_job(self.pipeline.content_config_hash(), NOW)
        self.assertEqual(job["status"], "drafted")
        payload = job["payload"]
        for row in payload["clusters"] + payload["drafts"]:
            row.pop("content_type", None)
        self.db.save_content_job(job["id"], job["config_hash"], "drafted", payload,
                                 parse_date(job["expires_at"]), NOW)
        stats = {"generated": 0}
        with (patch.object(self.ai, "rank", wraps=self.ai.rank) as rank,
              patch.object(self.ai, "compose", wraps=self.ai.compose) as compose,
              patch.object(self.ai, "audit", wraps=self.ai.audit) as audit):
            self.pipeline.generate(NOW, "legacy-draft-replay", 1, stats)
        rank.assert_not_called()
        compose.assert_not_called()
        audit.assert_called_once()
        self.assertEqual(stats["generated"], 1)
        evidence = json.loads(self.db.posts(["ready"])[0]["evidence_json"])
        self.assertEqual(evidence["content_category"]["content_type"], "other")


if __name__ == "__main__":
    unittest.main()
