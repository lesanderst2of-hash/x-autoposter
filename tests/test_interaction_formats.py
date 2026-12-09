"""Contextual text invitations stay ordinary, evidence-checked posts; no live calls."""

import copy
import unittest
from unittest.mock import patch

from test_system import Base, NOW
from xautoposter.ai import AUDIT, COMPOSE, OpenAI, request_payload
from xautoposter.config import load
from xautoposter.demo import FixtureAI, news_fixtures
from xautoposter.quality import draft_check, eligible_clusters, review_passes


class InteractionDraftTests(unittest.TestCase):
    def setUp(self):
        self.cfg = load()
        self.cfg["editorial"].update(min_quality_score=75, min_value_score=75)
        self.news = [news_fixtures(NOW, count=6)[5]]
        fixture = FixtureAI()
        self.cluster = eligible_clusters(fixture.rank(self.news, [], NOW), self.news,
                                         self.cfg, [])[0]
        self.cluster["content_type"] = "tool_review"
        self.draft = fixture.compose([self.cluster], NOW)[0]
        self.draft.update(content_type="tool_review", body=(
            "Fir 给文档服务增加了导出。你换工具时先看 A 内容能搬走，还是 B 界面顺手？也可以选别的。"
        ))

    def test_letter_choices_keep_evidence_category_and_source(self):
        original = copy.deepcopy(self.cluster)
        checked, reason = draft_check(self.draft, self.cluster, self.cfg, [])
        self.assertIsNone(reason)
        self.assertEqual(checked["content_type"], "tool_review")
        self.assertEqual(checked["claims"], self.draft["claims"])
        self.assertTrue(checked["text"].endswith(self.news[0]["url"]))
        self.assertEqual(self.cluster, original)

    def test_question_and_options_cannot_introduce_numeric_claims(self):
        for ending in ("它能省下99991元吗？", "A 免费，B 每月99991元？", "已有99991人投票，你呢？"):
            with self.subTest(ending=ending):
                self.draft["body"] = "Fir 增加文档导出。" + ending
                self.assertEqual(draft_check(self.draft, self.cluster, self.cfg, [])[1],
                                 "unsupported_number")

    def test_invitation_without_evidence_is_not_a_publishable_draft(self):
        self.draft["claims"] = []
        self.assertEqual(draft_check(self.draft, self.cluster, self.cfg, [])[1],
                         "no_evidence_claims")

    def test_attributed_external_poll_numbers_still_require_real_evidence(self):
        summary = "Fir 的公开问卷有42份回答；这是虚构测试资料，不是真实问卷。"
        self.cluster["news"][0]["summary"] = summary
        self.draft["claims"] = [{"source_id": self.news[0]["id"],
                                 "statement": summary, "quote": summary}]
        self.draft["body"] = "Fir 问卷记录了42份回答。这是它的问卷，不是这里投出的结果。你更在意 A 导出，还是 B 界面？"
        checked, reason = draft_check(self.draft, self.cluster, self.cfg, [])
        self.assertIsNone(reason)
        self.assertIn("42", checked["text"])
        self.draft["body"] = self.draft["body"].replace("42", "99991")
        self.assertEqual(draft_check(self.draft, self.cluster, self.cfg, [])[1],
                         "unsupported_number")

    def test_question_cannot_launder_invented_firsthand_use(self):
        self.draft["body"] = "我试过 Fir，导出不错。你会选 A 导出方便，还是 B 界面顺手？"
        self.assertEqual(draft_check(self.draft, self.cluster, self.cfg, [])[1],
                         "unsupported_firsthand_experience")

    def test_invitation_does_not_bypass_independent_review(self):
        review = dict(quality_score=90, all_facts_supported=True, safe=True,
                      original=True, relevant=True, duplicate=False, style_issue="none")
        self.assertTrue(review_passes(review, self.cfg))
        for field, value in (("all_facts_supported", False), ("safe", False),
                             ("duplicate", True), ("quality_score", 74)):
            with self.subTest(field=field):
                self.assertFalse(review_passes({**review, field: value}, self.cfg))

    def test_compose_and_independent_audit_receive_capability_boundaries(self):
        client = OpenAI(None, None, None, self.cfg)
        for stage, schema, key in (("compose", COMPOSE, "posts"), ("audit", AUDIT, "reviews")):
            with self.subTest(stage=stage), patch.object(client, "call", return_value={key: []}) as call:
                if stage == "compose":
                    client.compose([self.cluster], NOW, [{"text": "A还是B？"}])
                else:
                    checked, reason = draft_check(self.draft, self.cluster, self.cfg, [])
                    self.assertIsNone(reason)
                    client.audit([checked], [], NOW)
                instruction, data = call.call_args.args[1:3]
                payload = request_payload(self.cfg, stage, instruction, data, schema)
                self.assertIn("A/B preference", payload["instructions"])
                self.assertIn("native", payload["instructions"])
                self.assertIn("vote", payload["instructions"])
                self.assertIn("Verifiable external poll results", payload["instructions"])
                self.assertEqual(payload["text"]["format"]["schema"], schema)
                # No native-poll publishing fields, invented results or new category are returned.
                self.assertNotIn("poll", COMPOSE["properties"]["posts"]["items"]["properties"])
                self.assertNotIn("poll", data)
                if stage == "audit":
                    self.assertIn("every option", instruction)
                    self.assertIn("not a forced binary choice", instruction)


class InteractionPipelineTests(Base):
    def compose_invitation(self, original, clusters, now, recent=None):
        drafts = original(clusters, now, recent)
        for draft in drafts:
            draft["body"] += "你会先看 A 原始资料，还是 B 方法说明？也可以说别的。"
        return drafts

    def test_same_three_stages_without_extra_ai_or_publication(self):
        original = self.ai.compose
        with patch.object(self.ai, "compose", side_effect=lambda *args: self.compose_invitation(original, *args)):
            self.pipeline.generate(NOW, "interaction-offline", 1, {"generated": 0})
        self.assertEqual(self.ai.calls, 3)
        self.assertEqual(len(self.db.posts(["ready"])), 1)
        self.assertIn("A 原始资料", self.db.posts(["ready"])[0]["text"])
        self.assertEqual(self.buffer.create_calls, 0)

    def test_independent_factual_rejection_does_not_leave_ready_content(self):
        original_compose, original_audit = self.ai.compose, self.ai.audit

        def reject(drafts, recent, now):
            return [{**review, "all_facts_supported": False} for review in original_audit(drafts, recent, now)]

        with (patch.object(self.ai, "compose", side_effect=lambda *args: self.compose_invitation(original_compose, *args)),
              patch.object(self.ai, "audit", side_effect=reject)):
            self.pipeline.generate(NOW, "interaction-rejected-offline", 1, {"generated": 0})
        self.assertEqual(self.ai.calls, 3)
        self.assertEqual(self.db.posts(["ready", "queued"]), [])
        self.assertEqual(self.buffer.create_calls, 0)


if __name__ == "__main__":
    unittest.main()
