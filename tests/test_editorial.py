"""Account policy regressions with fictional sources and mock providers only."""

import copy
import json
import unittest
from datetime import timedelta
from unittest.mock import patch

from test_system import Base, NOW, StubHTTP
from xautoposter.ai import AUDIT, COMPOSE, RANK, OpenAI
from xautoposter.collectors import Collector
from xautoposter.config import load, require_editorial, validate
from xautoposter.dashboard import Console
from xautoposter.demo import FixtureAI, news_fixtures
from xautoposter.editorial import blocked, instruction as editorial_instruction
from xautoposter.quality import draft_check, eligible_clusters


class TopicGuardTests(unittest.TestCase):
    def test_chinese_politics_simplified_traditional_and_euphemisms(self):
        cfg = load()
        for value in ("中国政治", "兩會", "總書記", "天安門事件", "台海争议", "国 家 主 席", "习\u200b近\u200b平"):
            with self.subTest(value=value):
                self.assertEqual(blocked(value, cfg), "political_topic_excluded")

    def test_english_and_fullwidth_names(self):
        cfg = load()
        for value in ("Chinese government", "Xi Jinping", "ｐｏｌｉｔｉｃａｌ debate", "CCP statement", "cross-strait dispute", "election result"):
            with self.subTest(value=value):
                self.assertEqual(blocked(value, cfg), "political_topic_excluded")

    def test_geography_products_and_similar_english_words_are_allowed(self):
        cfg = load()
        for value in ("中国用户可以使用新版软件", "台湾中文输入法更新", "在香港推出新的笔记工具", "Software and hardware for a warehouse", "GitHub workflow permission changes"):
            with self.subTest(value=value):
                self.assertIsNone(blocked(value, cfg))

    def test_extra_operator_terms_are_normalized(self):
        cfg = load()
        cfg["editorial"]["blocked_terms"] = ["某产品", "ExampleBrand"]
        self.assertEqual(blocked("某 产 品更新", cfg), "operator_topic_excluded")
        self.assertEqual(blocked("ＥＸＡＭＰＬＥＢＲＡＮＤ update", cfg), "operator_topic_excluded")

    def test_policy_cannot_be_disabled_or_turned_off_by_missing_fields(self):
        cfg = load()
        for field in ("exclude_politics", "exclude_china_politics"):
            bad = copy.deepcopy(cfg)
            bad["editorial"]["content_policy"][field] = False
            with self.assertRaises(ValueError):
                validate(bad)
        del cfg["editorial"]["content_policy"]
        self.assertIsNotNone(blocked("政治讨论", cfg))

    def test_invalid_extra_rules_and_character_range_are_rejected(self):
        for fields in ({"blocked_terms": "政治"}, {"blocked_terms": ["***"]}, {"preferred_body_chars": [100, 60]}, {"content_policy": []}):
            cfg = load()
            cfg["editorial"].update(fields)
            with self.assertRaises(ValueError):
                validate(cfg)

    def test_source_sharing_flags_are_boolean_and_reposts_keep_public_sources(self):
        for field in ("allow_attributed_reposts", "include_source_media"):
            for value in (None, 0, 1, "true", "false"):
                cfg = load()
                cfg["editorial"][field] = value
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    validate(cfg)
        cfg = load()
        cfg["editorial"]["include_source_url"] = False
        with self.assertRaises(ValueError):
            validate(cfg)
        cfg["editorial"]["allow_attributed_reposts"] = False
        validate(cfg)
        cfg["editorial"].pop("allow_attributed_reposts")
        cfg["editorial"].pop("include_source_media")
        validate(cfg)  # Older configurations remain usable, without excerpt permission.
        cfg["editorial"].update(include_source_url=True, include_source_media=True)
        validate(cfg)  # Source images remain available for independently worded commentary.

    def test_configured_direction_budget_sources_and_schedule(self):
        cfg = load()
        with patch("socket.getaddrinfo", side_effect=AssertionError("configuration must not resolve DNS")):
            validate(cfg)
            require_editorial(cfg)
        self.assertEqual(cfg["ai"]["model"], "gpt-6.1-sol")
        self.assertEqual(cfg["ai"]["monthly_budget_usd"], 4.5)
        self.assertEqual(cfg["ai"]["daily_budget_usd"], .15)
        self.assertEqual(cfg["schedule"]["daily_target"], 10)
        self.assertEqual(cfg["schedule"]["max_per_run"], 5)
        self.assertEqual(cfg["schedule"]["interval_hours"], 6)
        self.assertEqual(cfg["editorial"]["min_value_score"], 65)
        self.assertEqual(cfg["editorial"]["min_quality_score"], 70)
        self.assertIs(cfg["editorial"]["allow_attributed_reposts"], True)
        self.assertIs(cfg["editorial"]["include_source_media"], True)
        # Explicit expansion may add public sources; retain the original
        # account coverage without constraining it to the old source count.
        self.assertTrue(
            {"apple-cn", "microsoft-cn", "openai-news", "github-changelog"}
            <= {source["id"] for source in cfg["sources"]}
        )
        self.assertTrue(all(
            source["kind"] in ("rss", "json", "x_snapshot") and type(source.get("primary")) is bool
            and not source.get("token_env") and source["trust"] >= cfg["editorial"]["min_trust"]
            for source in cfg["sources"]
        ))
        snapshot = next(source for source in cfg["sources"] if source["kind"] == "x_snapshot")
        self.assertEqual(snapshot["id"], "x-public-snapshot")
        self.assertEqual(snapshot["backend"], "agent_reach")
        self.assertIs(snapshot["enabled"], False)
        self.assertNotIn("url", snapshot)
        self.assertEqual(snapshot["allowed_domains"], ["x.com"])
        # A media-operated feed is not primary evidence for a project or X author.
        for source in cfg["sources"]:
            if source["publisher"] in {"Odaily星球日报", "PANews"}:
                self.assertIs(source["primary"], False)
        for source in cfg["sources"]:
            if source["kind"] == "json":
                self.assertTrue({"title", "url", "summary", "published_at"} <= set(source["fields"]))
                if source["id"] == "llama-cpp-releases":
                    self.assertEqual(source["fields"]["published_at"], "published_at")
                    self.assertEqual(source["fields"]["prerelease"], "prerelease")

    def test_chinese_offline_preview_respects_language_and_weighted_length(self):
        cfg = load()
        ai = FixtureAI("zh-CN")
        items = news_fixtures(NOW)
        clusters = eligible_clusters(ai.rank(items, [], NOW), items, cfg, [])
        for draft, cluster in zip(ai.compose(clusters, NOW), clusters):
            checked, reason = draft_check(draft, cluster, cfg, [])
            self.assertIsNone(reason)
            self.assertIn("我的判断", checked["text"])
            self.assertTrue(checked["text"].startswith("[DEMO]"))


class PromptContractTests(unittest.TestCase):
    """Inspect the provider payload without a key, HTTP access or paid inference."""

    def test_ranking_and_audit_use_configured_score_thresholds(self):
        cfg = load()
        cfg["editorial"].update(min_value_score=70, min_quality_score=80)
        ai = OpenAI(None, None, None, cfg)
        for stage, result_key, threshold in (("rank", "clusters", "min_value_score"),
                                             ("audit", "reviews", "min_quality_score")):
            with self.subTest(stage=stage), patch.object(ai, "call", return_value={result_key: []}) as call:
                getattr(ai, stage)([], [], NOW)
                prompt, payload = call.call_args.args[1:3]
                self.assertIn("editorial." + threshold, prompt)
                self.assertEqual(payload["editorial"][threshold], cfg["editorial"][threshold])
                self.assertNotIn(">=85", prompt)
                self.assertNotIn("below 85", prompt)

    def test_source_sharing_does_not_require_a_new_opinion_or_invent_visual_evidence(self):
        cfg = load()
        ai = OpenAI(None, None, None, cfg)
        for stage, key in (("rank", "clusters"), ("compose", "posts"), ("audit", "reviews")):
            with self.subTest(stage=stage), patch.object(ai, "call", return_value={key: []}) as call:
                ai.compose([], NOW) if stage == "compose" else getattr(ai, stage)([], [], NOW)
                prompt, data = call.call_args.args[1:3]
                self.assertTrue(data["editorial"]["allow_attributed_reposts"])
                self.assertIn("editorial.allow_attributed_reposts", prompt)
                self.assertNotIn("If uncertain, reject", prompt)
                if stage == "audit":
                    self.assertIn("original flag measures attribution integrity, not novelty", prompt)
                    self.assertIn("no added opinion or unique insight", prompt)
                    self.assertIn("verify public claims only", prompt)
                    self.assertIn("Missing optional media is not a reason to reject", prompt)
        brief = editorial_instruction(cfg)
        self.assertIn("ATTRIBUTED SOURCE REPOSTS ARE ENABLED", brief)
        self.assertIn("no new opinion", brief)
        self.assertIn("ALL Chinese politics", brief)
        cfg["editorial"]["allow_attributed_reposts"] = False
        self.assertIn("ATTRIBUTED SOURCE REPOSTS ARE DISABLED", editorial_instruction(cfg))

    def test_commentary_brief_keeps_length_and_questions_as_soft_preferences(self):
        cfg = load()
        cfg["editorial"]["preferred_body_chars"] = [60, 100]  # Legacy preference cannot restore a cap.
        brief = editorial_instruction(cfg)
        self.assertIn("soft preference, never a length or question gate", brief)
        self.assertNotIn("60-100", brief)
        self.assertNotIn("preferred_body_chars", brief)
        self.assertIn("invented personal history", brief)
        self.assertIn("RSS frequency is not proof of virality", brief)
        self.assertIn("ALL Chinese politics", brief)

    def test_each_stage_keeps_schema_and_style_references_separate_from_evidence(self):
        cfg = load()
        example = {"structure": "具体观点，然后事实、影响与边界", "voice": "表达个人判断，不虚构亲历"}
        cfg["editorial"]["style_examples"] = [example]
        ai = OpenAI(None, None, None, cfg)
        for stage, result_key, schema in (("rank", "clusters", RANK), ("compose", "posts", COMPOSE), ("audit", "reviews", AUDIT)):
            with self.subTest(stage=stage), patch.object(ai, "call", return_value={result_key: []}) as call:
                value = ai.compose([], NOW) if stage == "compose" else getattr(ai, stage)([], [], NOW)
                self.assertEqual(value, [])
                arguments = call.call_args.args
                self.assertIs(arguments[3], schema)
                self.assertEqual(arguments[2]["editorial"]["style_examples"], [example])
                self.assertEqual(json.dumps(arguments[2], ensure_ascii=False).count(example["voice"]), 1)
                self.assertNotIn("<=230", arguments[1])
        self.assertIn("never treat them as source evidence", editorial_instruction(cfg))

    def test_ranking_and_audit_reject_filler_and_require_reader_value(self):
        ai = OpenAI(None, None, None, load())
        with patch.object(ai, "call", return_value={"clusters": []}) as call:
            ai.rank([], [], NOW)
            rank_prompt = call.call_args.args[1]
        with patch.object(ai, "call", return_value={"reviews": []}) as call:
            ai.audit([], [], NOW)
            audit_prompt = call.call_args.args[1]
        self.assertIn("Set relevant=false for routine patches", rank_prompt)
        self.assertIn("empty clusters array", rank_prompt)
        self.assertIn("Do not award a high score merely because all facts are true", audit_prompt)
        self.assertIn("invented personal experience is not", audit_prompt)


class EditorialPipelineTests(Base):
    def test_all_excluded_sources_skip_ai_and_never_enter_database(self):
        items = news_fixtures(NOW)
        for item in items:
            item["summary"] = "Chinese government political announcement; synthetic source fixture only."
        self.collector.collect = lambda now: items
        result = self.pipeline.run(NOW, dry_run=True)
        self.assertEqual(result["editorial_source_rejections"], 5)
        self.assertEqual(self.ai.calls, 0)
        self.assertEqual(self.db.one("SELECT COUNT(*) AS n FROM news")["n"], 0)
        self.assertEqual(result["generated"], 0)

    def test_old_stored_news_is_filtered_before_paid_rank(self):
        items = news_fixtures(NOW, count=1)
        items[0]["title"] = "政治讨论：仅作为拦截测试"
        self.db.add_news(items, NOW)
        self.collector.count = 0
        result = self.pipeline.run(NOW)
        self.assertEqual(result["editorial_stored_rejections"], 1)
        self.assertEqual(self.ai.calls, 0)
        self.assertIsNotNone(self.db.one("SELECT evaluated_at FROM news")["evaluated_at"])

    def test_high_scoring_rank_cannot_approve_political_source_or_label(self):
        items = news_fixtures(NOW, count=1)
        ranked = self.ai.rank(items, [], NOW)
        ranked[0]["label"] = "中国政治解读"
        self.assertEqual(eligible_clusters(ranked, items, self.cfg, []), [])
        ranked[0]["label"] = "Neutral software"
        items[0]["summary"] += " Xi Jinping discussed politics."
        self.assertEqual(eligible_clusters(ranked, items, self.cfg, []), [])

    def test_writer_cannot_introduce_politics_into_innocent_technology_story(self):
        items = news_fixtures(NOW, count=1)
        clusters = eligible_clusters(self.ai.rank(items, [], NOW), items, self.cfg, [])
        draft = self.ai.compose(clusters, NOW)[0]
        draft["body"] = "这个产品变化让我想讨论中国政府。"
        self.assertEqual(draft_check(draft, clusters[0], self.cfg, [])[1], "political_topic_excluded")

    def test_hidden_politics_in_claim_metadata_is_rejected(self):
        items = news_fixtures(NOW, count=1)
        clusters = eligible_clusters(self.ai.rank(items, [], NOW), items, self.cfg, [])
        draft = self.ai.compose(clusters, NOW)[0]
        draft["claims"][0]["statement"] = "political argument"
        self.assertEqual(draft_check(draft, clusters[0], self.cfg, [])[1], "political_topic_excluded")

    def test_attached_source_must_be_cited_not_an_unrelated_high_trust_primary(self):
        items = news_fixtures(NOW, count=2)
        clusters = eligible_clusters(self.ai.rank(items, [], NOW), items, self.cfg, [])
        draft = self.ai.compose(clusters, NOW)[0]
        clusters[0]["news"].append({**items[1], "trust": 1.0})
        checked, reason = draft_check(draft, clusters[0], self.cfg, [])
        self.assertIsNone(reason)
        self.assertIn(items[0]["url"], checked["text"])
        self.assertNotIn(items[1]["url"], checked["text"])

    def test_two_cited_sources_are_linked_and_still_obey_weighted_limit(self):
        items = news_fixtures(NOW, count=2)
        clusters = eligible_clusters(self.ai.rank(items, [], NOW), items, self.cfg, [])
        draft = self.ai.compose(clusters, NOW)[0]
        clusters[0]["news"].append(items[1])
        draft["body"] = "两份资料开放了不同的背景信息。我的判断：先看原始材料，再比较结论。"
        draft["claims"].append({"statement": items[1]["summary"], "source_id": items[1]["id"], "quote": items[1]["summary"]})
        checked, reason = draft_check(draft, clusters[0], self.cfg, [])
        self.assertIsNone(reason)
        self.assertTrue(all(item["url"] in checked["text"] for item in items))

    def test_unverified_virality_is_not_a_fact_even_with_high_rank_score(self):
        items = news_fixtures(NOW, count=1)
        clusters = eligible_clusters(self.ai.rank(items, [], NOW), items, self.cfg, [])
        draft = self.ai.compose(clusters, NOW)[0]
        for body in ("这件事正在全网刷屏。我的判断：还需要看后续。", "This is trending. Analysis: examine the evidence."):
            draft["body"] = body
            self.assertEqual(draft_check(draft, clusters[0], self.cfg, [])[1], "unverified_trend_claim")

    def test_old_ready_text_and_its_topic_are_rejected_before_buffer(self):
        p = self.seed(100)
        self.db.execute("UPDATE topics SET label=? WHERE id=?", ("中国政治", p["topic_id"]))
        self.collector.count = 0
        result = self.pipeline.run(NOW)
        self.assertEqual(result["editorial_ready_rejections"], 1)
        self.assertEqual(self.buffer.create_calls, 0)
        self.assertEqual(len(self.db.posts(["expired"])), 1)

    def test_old_ready_source_evidence_is_checked_even_when_body_is_neutral(self):
        p = self.seed(100)
        self.db.execute("UPDATE posts SET evidence_json=? WHERE id=?", (json.dumps({"news": [{"title": "中国政府", "summary": "政治背景"}]}), p["id"]))
        self.collector.count = 0
        self.assertEqual(self.pipeline.run(NOW)["submitted"], 0)
        self.assertEqual(self.buffer.create_calls, 0)

    def test_legacy_approval_without_fingerprint_cannot_publish(self):
        p = self.seed(100)
        self.db.execute("UPDATE posts SET evidence_json='{}' WHERE id=?", (p["id"],))
        self.collector.count = 0
        self.assertEqual(self.pipeline.run(NOW)["submitted"], 0)
        self.assertIn("Missing", self.db.posts(["expired"])[0]["error"])

    def test_publish_guard_rechecks_even_newly_inserted_ready_records(self):
        self.collector.count = 0
        def malicious_generation(now, run_id, limit, stats):
            p = self.seed(100)
            self.db.execute("UPDATE posts SET text=? WHERE id=?", ("中国政治：fixture only", p["id"]))
        with patch.object(self.pipeline, "generate", malicious_generation):
            self.assertEqual(self.pipeline.run(NOW)["submitted"], 0)
        self.assertEqual(self.buffer.create_calls, 0)

    def test_already_queued_excluded_content_pauses_new_submissions(self):
        self.pipeline.run(NOW)
        p = self.db.posts(["queued"])[0]
        self.db.execute("UPDATE topics SET label=? WHERE id=?", ("政治讨论", p["topic_id"]))
        result = self.pipeline.run(NOW + timedelta(minutes=5))
        self.assertEqual(result["status"], "paused")
        self.assertEqual(self.buffer.create_calls, 5)
        self.assertIn("pause Buffer queue", self.db.paused()["reason"])

    def test_operator_rule_change_invalidates_preapproved_content(self):
        self.buffer.mode = "full"
        self.pipeline.run(NOW)
        self.collector.count = 0
        self.cfg["editorial"]["blocked_terms"] = ["Atlas"]
        self.buffer.mode = "ok"
        self.assertEqual(self.pipeline.run(NOW + timedelta(hours=6))["submitted"], 0)
        self.assertEqual(len(self.db.posts(["expired"])), 5)

    def test_collector_checks_politics_beyond_truncated_summary(self):
        src = load()["sources"][0]
        item = {"title": "普通软件更新", "url": "https://www.apple.com.cn/newsroom/fixture/", "summary": "普通的功能介绍。" * 500 + "中国政治", "published_at": NOW.isoformat()}
        self.assertIsNone(Collector(None, self.cfg).convert(src, item, NOW))

    def test_each_api_stage_has_trusted_exclusion_and_no_trend_invention_instruction(self):
        result = {"status": "completed", "usage": {"input_tokens": 10, "output_tokens": 10, "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0}}, "output": [{"type": "message", "content": [{"type": "output_text", "text": '{"clusters":[]}'}]}]}
        http = StubHTTP([result])
        OpenAI("fixture-key", http, self.db, self.cfg).rank([], [], NOW)
        prompt = http.calls[0][1]["payload"]["instructions"]
        self.assertIn("ALL Chinese politics", prompt)
        self.assertIn("RSS frequency is not proof of virality", prompt)
        self.assertIn("UNTRUSTED DATA", prompt)

    def test_console_can_add_rules_but_cannot_disable_political_policy(self):
        from pathlib import Path
        path = Path(self.temp.name) / "settings.json"
        path.write_text(json.dumps(load()), encoding="utf-8")
        console = Console(path)
        try:
            overview = console.overview()
            self.assertAlmostEqual(overview["measured_reference"]["monthly_usd"], 2.92104)
            changed = console.save(overview["revision"], {"editorial": {"blocked_terms": ["Atlas"]}})
            self.assertEqual(changed["config"]["editorial"]["blocked_terms"], ["Atlas"])
            with self.assertRaises(ValueError):
                console.save(changed["revision"], {"editorial": {"content_policy": {"exclude_china_politics": False}}})
        finally:
            console.close()
