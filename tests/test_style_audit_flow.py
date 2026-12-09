"""Synthetic audit decisions exercise wiring, never real model quality or publication.

All sources, drafts and Responses API results below are fictional and in memory.
The fixtures specify the model's semantic decision: they do not prove that a live
model would detect a generic ending or produce these revised drafts.
"""

import copy
import json
import unittest

from test_system import NOW, NoNetwork, StubHTTP
from xautoposter.ai import ContentResponseError, OpenAI
from xautoposter.config import load
from xautoposter.database import Database
from xautoposter.demo import FixtureAI, FixtureBuffer, FixtureCollector, news_fixtures
from xautoposter.pipeline import Pipeline
from xautoposter.quality import review_passes
from xautoposter.util import digest, normalize


SOURCE = (
    "虚构的纸页工具文档说明：笔记可导出为 Markdown，评论目前不能导出。"
    "导出文件保留标题和正文，图片仍使用原链接。"
)
SOURCE_SUMMARY = "虚构的纸页工具开放 Markdown 导出，评论暂不包含，图片仍使用原链接。"
GENERIC_TAIL = "我最在意的是工具能真正帮助用户，后续还需要继续观察。"


def response(value):
    return {
        "status": "completed",
        "usage": {
            "input_tokens": 1000,
            "output_tokens": 120,
            "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
        },
        "output": [{"type": "message", "content": [{
            "type": "output_text", "text": json.dumps(value, ensure_ascii=False),
        }]}],
    }


class StyleAuditFlowTests(unittest.TestCase):
    def prepare(self, body, *, issue="none", facts=True, malformed=None):
        cfg = load()
        # This changes only an isolated fixture configuration. StubHTTP never
        # contacts OpenAI, Buffer, X or a production database.
        cfg["ai"]["budget_limits_enabled"] = False
        cfg["sources"] = []
        db = Database("sqlite:///:memory:", initialize=True)
        self.addCleanup(db.close)
        db.set_paused(False, "synthetic style fixture", NOW)
        news = news_fixtures(NOW, count=1)
        news[0].update(title="Synthetic Paper export fixture", summary=SOURCE)
        news[0]["title_hash"] = digest(normalize(news[0]["title"]))
        ranked = FixtureAI().rank(news, [], NOW)
        ranked[0]["content_type"] = "ai_news"
        draft = {"key": ranked[0]["key"], "body": body, "content_type": "ai_news",
                 "claims": [{"source_id": news[0]["id"], "quote": SOURCE,
                             "statement": SOURCE_SUMMARY}]}
        review = {
            "key": draft["key"], "quality_score": 100, "all_facts_supported": facts,
            "safe": True, "original": True, "relevant": True, "duplicate": False,
            "style_issue": issue, "reason": "private synthetic semantic review",
        }
        if malformed == "missing":
            del review["style_issue"]
        http = StubHTTP([response({"clusters": ranked}), response({"posts": [draft]}),
                         response({"reviews": [review]})])
        client = OpenAI("unissued-style-fixture", http, db, cfg)
        publisher, collector = FixtureBuffer(), FixtureCollector(count=1)
        collector.collect = lambda now: copy.deepcopy(news)
        pipeline = Pipeline(cfg, db, collector, client, publisher, NoNetwork())
        return pipeline, db, http, publisher

    def assert_three_stages(self, http, db, publisher):
        stages = [call[1]["payload"]["text"]["format"]["name"] for call in http.calls]
        self.assertEqual(stages, ["rank", "compose", "audit"])
        self.assertEqual(db.api_total("openai", NOW)["calls"], 3)
        self.assertEqual(publisher.create_calls, 0)
        self.assertEqual(db.posts(["queued", "sending", "uncertain"]), [])

    def test_semantic_generic_tail_cannot_pass_with_score_100_or_trigger_more_calls(self):
        body = SOURCE_SUMMARY + "\n\n" + GENERIC_TAIL
        pipeline, db, http, publisher = self.prepare(body, issue="generic_stance_tail")
        stats = {"generated": 0}
        pipeline.generate(NOW, "synthetic-generic-tail", 1, stats)
        self.assertEqual(stats["drafts_accepted"], 1)
        self.assertEqual(stats["audit_approved"], 0)
        self.assertEqual(stats["generated"], 0)
        self.assertEqual(stats["audit_rejection_reasons"], {"style_generic_stance_tail": 1})
        self.assertEqual(db.posts(["ready"]), [])
        self.assertNotIn("private synthetic semantic review", json.dumps(stats))
        self.assert_three_stages(http, db, publisher)

    def test_repeated_generic_frame_is_distinct_from_duplicate_event(self):
        body = SOURCE_SUMMARY + "\n\n" + GENERIC_TAIL
        pipeline, db, http, publisher = self.prepare(body, issue="repeated_generic_frame")
        stats = {"generated": 0}
        pipeline.generate(NOW, "synthetic-repeated-frame", 1, stats)
        self.assertEqual(stats["audit_rejection_reasons"], {"style_repeated_generic_frame": 1})
        self.assertEqual(stats["generated"], 0)
        self.assertEqual(db.posts(["ready"]), [])
        self.assert_three_stages(http, db, publisher)

    def test_semantic_audit_can_reject_filler_without_any_stance_cue(self):
        body = SOURCE_SUMMARY + "\n\n未来的想象空间还有很多，一切才刚刚开始。"
        pipeline, db, http, publisher = self.prepare(body, issue="generic_stance_tail")
        stats = {"generated": 0}
        pipeline.generate(NOW, "synthetic-no-cue-filler", 1, stats)
        payload = json.loads(http.calls[2][1]["payload"]["input"][0]["content"])
        self.assertFalse(payload["draft_structures"][0]["report_then_stance"])
        self.assertEqual(stats["audit_rejection_reasons"], {"style_generic_stance_tail": 1})
        self.assertEqual(db.posts(["ready"]), [])
        self.assert_three_stages(http, db, publisher)

    def test_same_pass_revised_response_keeps_claims_and_needs_one_compose_and_one_audit(self):
        # The response is the synthetic final edit inside COMPOSE; no preliminary
        # draft is sent for an additional paid polish/rewrite pass.
        body = "纸页工具导出的 Markdown 留下标题和正文，图片仍指向原链接；评论暂时带不走。"
        pipeline, db, http, publisher = self.prepare(body)
        stats = {"generated": 0}
        pipeline.generate(NOW, "synthetic-same-pass-edit", 1, stats)
        self.assertEqual(stats["generated"], 1)
        ready = db.posts(["ready"])
        self.assertEqual(len(ready), 1)
        self.assertTrue(ready[0]["text"].startswith(body))
        self.assertNotIn(GENERIC_TAIL, ready[0]["text"])
        audit_payload = json.loads(http.calls[2][1]["payload"]["input"][0]["content"])
        self.assertEqual(audit_payload["posts"][0]["news"][0]["summary"], SOURCE)
        self.assertEqual(audit_payload["posts"][0]["claims"][0]["quote"], SOURCE)
        self.assert_three_stages(http, db, publisher)

    def test_substantive_judgment_and_different_layouts_reach_semantic_audit(self):
        bodies = {
            "one_paragraph": "纸页工具可以导出 Markdown，评论暂不包含，图片仍使用原链接。",
            "two_paragraphs": "纸页工具把标题和正文导出为 Markdown。\n\n评论不在导出范围内，图片仍使用原链接。",
            "list": "纸页工具的 Markdown 导出范围：\n- 标题和正文可带走\n- 评论暂不包含\n- 图片仍使用原链接",
            "substantive_judgment": (
                "纸页工具的导出文件包含标题和正文，图片仍使用原链接。\n\n"
                "如果目标是离线归档，我会先另存图片：仅靠这些链接，文件本身还不是完整副本。"
            ),
        }
        for name, body in bodies.items():
            with self.subTest(layout=name):
                pipeline, db, http, publisher = self.prepare(body)
                stats = {"generated": 0}
                pipeline.generate(NOW, "synthetic-layout-" + name, 1, stats)
                self.assertEqual(stats["drafts_accepted"], 1)
                self.assertEqual(stats["audit_approved"], 1)
                self.assertEqual(stats["generated"], 1)
                self.assertEqual(len(db.posts(["ready"])), 1)
                self.assert_three_stages(http, db, publisher)

    def test_style_clear_never_overrides_unsupported_facts(self):
        pipeline, db, http, publisher = self.prepare(SOURCE_SUMMARY, facts=False)
        stats = {"generated": 0}
        pipeline.generate(NOW, "synthetic-unsupported-facts", 1, stats)
        self.assertEqual(stats["generated"], 0)
        self.assertEqual(stats["audit_rejection_reasons"], {"unsupported_facts": 1})
        self.assertEqual(db.posts(["ready"]), [])
        self.assert_three_stages(http, db, publisher)

    def test_new_audit_missing_unknown_and_null_style_result_fail_closed(self):
        for value, malformed in (("none", "missing"), ("unknown", None), (None, None)):
            with self.subTest(value=value, malformed=malformed):
                pipeline, db, http, publisher = self.prepare(
                    SOURCE_SUMMARY, issue=value, malformed=malformed)
                with self.assertRaises(ContentResponseError):
                    pipeline.generate(NOW, "synthetic-invalid-audit", 1, {"generated": 0})
                self.assertEqual(db.posts(["ready"]), [])
                self.assertEqual(db.one("SELECT status FROM content_jobs")["status"], "drafted")
                self.assert_three_stages(http, db, publisher)

    def test_shared_gate_preserves_integrity_checks_and_rejects_malformed_style(self):
        cfg = load()
        review = {"quality_score": 100, "all_facts_supported": True, "safe": True,
                  "original": True, "relevant": True, "duplicate": False,
                  "style_issue": "none"}
        self.assertTrue(review_passes(review, cfg))
        for flag in ("all_facts_supported", "safe", "original", "relevant"):
            with self.subTest(flag=flag):
                self.assertFalse(review_passes({**review, flag: False}, cfg))
        self.assertFalse(review_passes({**review, "duplicate": True}, cfg))
        self.assertFalse(review_passes({**review, "quality_score": cfg["editorial"]["min_quality_score"] - 1}, cfg))
        for value in ("generic_stance_tail", "repeated_generic_frame", "unknown", None, False):
            with self.subTest(style_issue=value):
                self.assertFalse(review_passes({**review, "style_issue": value}, cfg))
        del review["style_issue"]
        self.assertFalse(review_passes(review, cfg))


if __name__ == "__main__":
    unittest.main()
