"""Offline style observations; invented contexts below are synthetic fixtures.

Only the quoted tail fragments in test_user_reported_fragments are from the
user's diagnosis. They are not complete retrieved posts or source evidence.
"""

import unittest
from unittest.mock import patch

from test_system import NOW
from xautoposter.ai import OpenAI
from xautoposter.config import load
from xautoposter.content_strategy import structure_context, structure_features


class StructureContextTests(unittest.TestCase):
    def test_actual_history_reports_explicit_patterns_but_does_not_ban_two_paragraphs(self):
        rows = [{"text": "甲发布新工具。\n\n我觉得真正值得关注的是它的未来。"},
                {"text": "乙上线新服务。\n\n这意味着行业将改变。"},
                {"text": "丙是开源项目。\n\n文档列出了本地部署步骤。"}]
        result = structure_context(rows)
        self.assertEqual(result["sample_count"], 3)
        self.assertEqual(result["explicit_news_then_view_count"], 2)
        self.assertEqual(result["paragraph_counts"], {"2": 3})
        self.assertEqual(result["soft_reminders"], ["explicit_news_then_view", "report_then_stance"])
        self.assertEqual(result["report_then_stance_count"], 2)
        self.assertFalse(structure_features(rows[2]["text"])["explicit_news_then_view"])
        self.assertNotIn("reject", result)

    def test_history_window_does_not_claim_whole_account_or_include_url_as_paragraph(self):
        rows = [{"text": "这个细节有意思。\nhttps://example.org/docs"}] * 20
        result = structure_context(rows)
        self.assertEqual(result["sample_count"], 12)
        self.assertEqual(result["paragraph_counts"], {"1": 12})
        self.assertEqual(result["version"], 2)
        self.assertEqual(result["basis"], "bounded_recent_prefix_function_cues_not_semantic_verdicts")
        self.assertEqual(result["soft_reminders"], [])
        self.assertEqual(structure_context([])["sample_count"], 0)

    def test_user_reported_fragments_with_explicitly_synthetic_contexts(self):
        # Prefixes are invented only to exercise the transition. Ellipses are
        # gaps in the supplied fragments, not text recovered from X.
        fixtures = [
            ("【虚构上下文】作者按时间点介绍教程。\n\n我会先列清什么在动、怎么动…", "judgment"),
            ("【虚构上下文】这是一个协作项目。\n\n后续我更想看到…究竟花了多久", "expectation"),
            ("【虚构上下文】广告将进入聊天界面。\n\n我最在意的是…建议和付费推广能一眼分清", "judgment"),
        ]
        for text, tail in fixtures:
            with self.subTest(tail=tail, text=text):
                result = structure_features(text)
                self.assertTrue(result["report_then_stance"])
                self.assertEqual(result["stance_tail"], tail)
                self.assertFalse(result["explicit_news_then_view"])
                self.assertEqual(result["functional_shape"], "report_then_stance")
        context = structure_context([{"text": text} for text, _ in fixtures])
        self.assertEqual(context["explicit_news_then_view_count"], 0)
        self.assertEqual(context["report_then_stance_count"], 3)
        self.assertEqual(context["soft_reminders"], ["report_then_stance"])

    def test_same_functions_survive_paragraph_and_word_changes(self):
        endings = ["我赞成这种方向。", "我会先看它以后怎么做。", "后续我更想看到实际用途。"]
        for ending in endings:
            for boundary in ("。\n\n", "。", "，"):
                with self.subTest(ending=ending, boundary=boundary):
                    result = structure_features("作者今天谈工具协作" + boundary + ending)
                    self.assertTrue(result["report_then_stance"])
        self.assertTrue(structure_features("新工具来了。\n我觉得不错。")['report_then_stance'])
        question = structure_features("项目页面列出了两个入口。\n\n你在这个场景会选哪个？")
        self.assertTrue(question["report_then_stance"])
        self.assertEqual(question["stance_tail"], "question")

    def test_grounded_judgment_has_observed_details_not_automatic_approval(self):
        result = structure_features(
            "这个编辑器的文档列出离线导出方式。\n\n"
            "我会选它用于出差，因为文档说明无需联网；相比云端版，本地版仍然不能同步评论。"
        )
        self.assertTrue(result["report_then_stance"])
        self.assertEqual(result["tail_detail_cues"],
                         ["causal", "comparison", "condition", "source_reference"])
        self.assertNotIn("reject", result)
        self.assertNotIn("supported", result)
        self.assertNotIn("quality_score", result)
        context = structure_context([{"text": "作者介绍工具。\n我觉得不错。"}, {"text": "工具支持离线导出。\n我会先看文档，因为仍然不能同步。"}, {"text": "保留必要背景。"}])
        self.assertEqual(context["report_then_stance_count"], 2)
        self.assertEqual(context["detail_cued_stance_count"], 1)

    def test_attribution_and_quotes_do_not_become_account_stance(self):
        fixtures = [
            "作者今天谈工具协作。\n\n作者说：我会先看导出能力。",
            "项目页面介绍离线方案。\n\n开发者写道，我最在意的是部署步骤。",
            "作者今天谈工具协作。\n\n“我会先列清依赖关系。”",
            '作者今天谈工具协作。\n\n"我赞成这种方案。"',
        ]
        for text in fixtures:
            with self.subTest(text=text):
                result = structure_features(text)
                self.assertFalse(result["report_then_stance"])
                self.assertTrue(result["attributed_stance"])
        mixed = structure_features("作者说：“我会先看导出能力。”\n文档列了离线入口。\n我觉得这个方向不错。")
        self.assertTrue(mixed["attributed_stance"])
        self.assertTrue(mixed["report_then_stance"])

    def test_useful_two_paragraph_one_paragraph_lists_and_question_first(self):
        fixtures = [
            "本地版保留离线导出。\n\n云端版支持共享评论，两版用途不同。",
            "这个工具支持导出笔记，评论暂时不能导出。",
            "我会按文档的离线步骤配置，因为样例无需联网。",
            "你最需要带走哪种内容？\n文档列出了笔记和图片的导出方式。",
            "文档的操作顺序：\n- 选中笔记。\n- 导出为文件。",
            "项目提供两个入口：\nA. 我会先看离线入口。\nB. 我会先看协作入口。",
            "示例代码如下：\n```text\n我会先看这里\n```",
        ]
        for text in fixtures:
            with self.subTest(text=text):
                self.assertFalse(structure_features(text)["report_then_stance"])
        self.assertEqual(structure_features(fixtures[4])["functional_shape"], "list")
        self.assertEqual(structure_features(fixtures[5])["functional_shape"], "list")

    def test_only_bounded_recent_prefix_counts_and_no_paragraph_quota(self):
        report_stance = {"text": "作者今天谈工具协作。\n我赞成这个方向。"}
        useful_two = {"text": "文档列出离线入口。\n云端入口提供协作。"}
        context = structure_context([useful_two] * 12 + [report_stance] * 8)
        self.assertEqual(context["report_then_stance_count"], 0)
        self.assertEqual(context["paragraph_counts"], {"2": 12})
        self.assertEqual(context["soft_reminders"], [])
        self.assertEqual(context["functional_shape_counts"], {"other": 12})
        self.assertEqual(structure_context([report_stance] * 2)["soft_reminders"], [])

    def test_unusable_history_entries_and_urls_do_not_supply_stance(self):
        context = structure_context([None, {}, {"text": None}, {"text": ""},
                                     {"text": "文档包含离线入口。\nhttps://example.org/我会"}])
        self.assertEqual(context["sample_count"], 1)
        self.assertEqual(context["report_then_stance_count"], 0)
        self.assertEqual(context["paragraph_counts"], {"1": 1})

    def test_compose_and_audit_share_measured_history_without_new_calls_or_acceptance_flags(self):
        client = OpenAI(None, None, None, load())
        history = [{"text": "A方案还是B方案？"}] * 3
        with patch.object(client, "call", return_value={"posts": []}) as compose:
            client.compose([], NOW, history)
        with patch.object(client, "call", return_value={"reviews": []}) as audit:
            client.audit([{"key": "fixture", "text": "先解释这个限制。\n\n再补充必要背景。",
                           "claims": [], "cluster": {"news": [], "content_type": "project_intro"}}], history, NOW)
        compose_data, audit_data = compose.call_args.args[2], audit.call_args.args[2]
        self.assertEqual(compose_data["structure_context"], audit_data["structure_context"])
        self.assertEqual(audit_data["draft_structures"][0]["paragraphs"], 2)
        self.assertFalse(audit_data["draft_structures"][0]["explicit_news_then_view"])
        self.assertEqual(compose.call_count, 1)
        self.assertEqual(audit.call_count, 1)
        self.assertNotIn("quality_score", audit_data["draft_structures"][0])
        self.assertIn("There is no required fact-then-opinion", compose.call_args.args[1])
        self.assertIn("An extra opinion is optional", audit.call_args.args[1])

    def test_audit_batch_counts_stay_separate_from_prior_publications(self):
        client = OpenAI(None, None, None, load())
        posts = [{"key": str(index), "text": "作者今天谈工具协作。\n我赞成这个方向。",
                  "claims": [], "cluster": {"news": [], "content_type": "hot_take"}}
                 for index in range(3)]
        with patch.object(client, "call", return_value={"reviews": []}) as audit:
            client.audit(posts, [], NOW)
        data = audit.call_args.args[2]
        self.assertEqual(data["structure_context"]["sample_count"], 0)
        self.assertEqual(data["batch_structure_context"]["sample_count"], 3)
        self.assertEqual(data["batch_structure_context"]["report_then_stance_count"], 3)
        self.assertEqual(data["batch_structure_context"]["soft_reminders"], ["report_then_stance"])
        self.assertEqual([row["key"] for row in data["draft_structures"]], ["0", "1", "2"])


if __name__ == "__main__":
    unittest.main()
