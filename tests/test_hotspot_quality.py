"""Synthetic free preselection fixtures; no external providers or account data."""

import copy
import unittest
from unittest.mock import patch

from xautoposter import x_cli_tracking as CLI
from xautoposter import x_hotspots as HOT
from tests.test_x_cli_tracking import Reader, config, output, record
from tests.test_x_hotspots import BODY, LINK, NOW, SETTINGS, row


PITCH = "26岁，170cm，55kg，在{city}想认识一个聊得来的人，一起分享生活。慢热但真诚，期待遇见有趣的你。 #{city}"
CITIES = ("北京", "上海", "广州", "深圳", "杭州", "南京", "苏州", "成都", "重庆", "长沙", "武汉", "厦门", "青岛", "济南", "石家庄")


class HotspotQualityTests(unittest.TestCase):
    def test_city_swaps_do_not_manufacture_independent_discussion(self):
        records = [row(str(500 + i), str(600 + i), f"fixture{i}", text=PITCH.format(city=city))
                   for i, city in enumerate(CITIES)]
        before = copy.deepcopy(records)
        topics = HOT.build_hotspots(records, {**SETTINGS, "discovery_mode": "broad"}, NOW)
        self.assertEqual(len(topics), 1)
        topic = topics[0]
        self.assertEqual(topic["independent_authors"], 1)
        self.assertEqual(topic["score_components"]["independent_discussion"], 0)
        self.assertNotIn("independent_discussion", topic["signals"])
        self.assertIn("copied_statements_collapsed", topic["reason_codes"])
        self.assertIn("advertising", topic["reason_codes"])
        self.assertFalse(topic["eligible"])
        self.assertEqual(records, before)
        self.assertEqual(set(topic), HOT.TOPIC_FIELDS)

    def test_low_information_solicitation_normalizes_cosmetic_obfuscation(self):
        for text in (PITCH.format(city="杭州"), PITCH.format(city="杭州").replace("170cm", "１７０ＣＭ"),
                     PITCH.format(city="杭州").replace("想认识", "想认\u200b识"),
                     "工具服务全网最低，限时优惠，现在私信咨询。",
                     "工具服務全網最低，限時優惠，現在私信咨詢。"):
            with self.subTest(text=text):
                self.assertTrue(HOT.is_low_information_promotion(text))

    def test_normal_life_entertainment_games_and_product_discussions_remain(self):
        texts = [
            "我身高170cm、体重55kg，这次旅行终于不用挤夜班车了。昨晚在杭州逛书店，店员推荐的漫画比热门景点更有意思。",
            "电影里最意外的是配角的变化，前半段觉得他很吵，结尾那个沉默反而最打动我。你们更喜欢哪个人物？",
            "新游戏的地图标记终于能关掉了。我更喜欢自己寻找路线，但担心错过支线任务，希望更新说明把两种模式解释清楚。",
            "我发布了一个小工具，导出时可以保留目录结构，免费版本也能离线使用。文档说明了文件格式限制，欢迎反馈遇到的问题。",
            "170cm、55kg只是个人资料，不能证明对方身份。有些网友把相同模板改个城市，写成想认识一个聊得来的人，期待遇见有趣的你；要警惕这种话术。",
            "为了组建周末桌游小队，想认识几个聊得来的人。慢热但真诚，期待遇见有趣的你；我们希望每次活动都先公开游戏规则。",
            "我需要给开源项目招代理测试人，这个职位要核对每个地区的兼容性文档，欢迎提交正式问题记录。",
        ]
        for text in texts:
            with self.subTest(text=text):
                self.assertFalse(HOT.is_low_information_promotion(text))
                topic = HOT.build_hotspots([row(text=text)], {**SETTINGS, "discovery_mode": "broad"}, NOW)[0]
                self.assertTrue(topic["eligible"])

    def test_quoted_promotional_slogan_in_criticism_is_not_an_advertisement(self):
        text = "我不接受卖家喊“全网最低、限时优惠”，再要求消费者联系我付款。商家公开价格与保修条款才能比较，别靠私聊制造信息差。"
        self.assertFalse(HOT.is_low_information_promotion(text))
        topic = HOT.build_hotspots([row(text=text)], {**SETTINGS, "discovery_mode": "broad"}, NOW)[0]
        self.assertTrue(topic["eligible"])

    def test_distinct_number_and_stance_do_not_collapse_even_in_long_quote_context(self):
        common = BODY * 5
        for first, second in ((common + "新增了12个入口。", common + "新增了15个入口。"),
                              (common + "我支持这个方案。", common + "我反对这个方案。"),
                              (common + "I recommend it.", common + "I do not recommend it."),
                              (common + "这次改动很好用。", common + "这次改动很难用。"),
                              (common + "现场在北京举办。", common + "现场在上海举办。")):
            with self.subTest(first=first[-30:], second=second[-30:]):
                self.assertFalse(HOT.copied_statement(first, second))
                topic = HOT.build_hotspots([
                    row(text=first + " " + LINK),
                    row("67890", "33333", "another", text=second + " " + LINK),
                ], SETTINGS, NOW)[0]
                self.assertEqual(topic["independent_authors"], 2)

    def test_cosmetic_copies_collapse_without_provider_or_counter_inference(self):
        self.assertTrue(HOT.copied_statement(BODY, BODY.replace("，", "！ ").replace("钱包", "钱\u200b包")))
        self.assertTrue(HOT.copied_statement(BODY + " https://a.example/post", BODY + " https://b.example/post"))
        # Shared subject and link do not erase a different substantive question.
        other = "钱包恢复流程应明确异常情况下找谁处理，我更想知道是否支持遗失全部备份后的申诉。说明页面需要给出真正可执行的步骤。"
        self.assertFalse(HOT.copied_statement(BODY + LINK, other + LINK))

    def test_repeated_text_comparison_is_bounded_for_long_untrusted_input(self):
        first = BODY * 300
        second = first + "补充说明"
        with patch.object(HOT, "SequenceMatcher", side_effect=AssertionError("unbounded sequence comparison")):
            HOT.copied_statement(first, second)
            self.assertTrue(HOT.copied_statement(first, first))

    def test_promotion_is_rejected_before_news_candidates_with_existing_report_contract(self):
        cfg = config()
        cfg["x_tracking"]["watch_accounts"] = ["fixture"]
        reader = Reader(output([record(text=PITCH.format(city="杭州"))]), output([]))
        with patch.object(CLI, "now_utc", return_value=NOW):
            report = CLI.collect_cli_sample(cfg, reader, NOW)
        self.assertEqual(report["status"], "sampled")
        self.assertEqual(report["filter_counts"].get("advertising"), 1)
        self.assertEqual(report["records"], [])
        self.assertIsNotNone(CLI.validate_cli_report(report, cfg, NOW))
        self.assertEqual(CLI.cli_report_to_news(report, cfg, NOW), ([], {}))
        self.assertEqual((report["ai_calls"], report["publication_calls"]), (0, 0))

    def test_news_supporting_record_does_not_copy_first_statement(self):
        cfg = config()
        text = BODY + " " + LINK
        samples = [record("12345", "22222", "one", text=text), record("23456", "33333", "two", text=text)]
        with patch.object(CLI, "now_utc", return_value=NOW):
            report = CLI.collect_cli_sample(cfg, Reader(output(samples)), NOW)
        self.assertIsNotNone(CLI.validate_cli_report(report, cfg, NOW))
        news, context = CLI.cli_report_to_news(report, cfg, NOW)
        self.assertEqual(len(news), 1)
        self.assertEqual(len(context), 1)
        self.assertEqual(report["topics"][0]["independent_authors"], 1)

    def test_news_keeps_substantive_alternative_context(self):
        cfg = config()
        samples = [record("12345", "22222", "one", text=BODY + " " + LINK),
                   record("23456", "33333", "two", text="钱包的新恢复步骤最容易卡在重新授权设备。我想看看帮助页面有没有解释异常情况，跟进这份原始说明比较有意义。 " + LINK)]
        with patch.object(CLI, "now_utc", return_value=NOW):
            report = CLI.collect_cli_sample(cfg, Reader(output(samples)), NOW)
        self.assertIsNotNone(CLI.validate_cli_report(report, cfg, NOW))
        self.assertEqual(len(CLI.cli_report_to_news(report, cfg, NOW)[0]), 2)


if __name__ == "__main__":
    unittest.main()
