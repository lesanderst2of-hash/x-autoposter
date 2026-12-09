"""Cross-topic sampling and display contract, offline and no model calls."""

import copy
import json
import unittest
from datetime import timedelta
from pathlib import Path
from xautoposter import x_cli_tracking as cli
from xautoposter.x_trends import validate_tracker
from xautoposter.x_tracking_display import display_settings
from test_x_cli_tracking import NOW, config, record, output, Reader

BODY = "这场演唱会临时更改了入场流程，主办方公告只说明安检提前开放，没有说明原来的座位安排是否会受到影响。"


def broad_config():
    cfg = config()
    cfg["x_tracking"].update(
        discovery_mode="broad",
        keywords=[
            "科技",
            "游戏",
            "电影",
            "工作",
            "体育",
            "消费",
            "生活",
            "教育",
            "音乐",
            "比赛",
            "创业",
            "开源",
            "比特币",
        ],
    )
    return cfg


class WideTrendsTests(unittest.TestCase):
    def test_legacy_mode_and_fingerprints_are_not_silently_changed(self):
        cfg = config()
        settings = validate_tracker(cfg["x_tracking"])
        self.assertNotIn("discovery_mode", settings)
        self.assertEqual(len(cli._search_queries(settings, NOW)), 1)
        broad = copy.deepcopy(settings)
        broad["discovery_mode"] = "broad"
        self.assertNotEqual(cli._fingerprints(settings), cli._fingerprints(broad))
        with self.assertRaises(ValueError):
            validate_tracker({**settings, "discovery_mode": "anything"})

    def test_broad_search_really_removes_keyword_gate_and_rotates_bounded_topics(self):
        s = validate_tracker(broad_config()["x_tracking"])
        a = cli._search_queries(s, NOW)
        b = cli._search_queries(s, NOW + timedelta(hours=2))
        self.assertEqual(len(a), 3)
        self.assertEqual(a[0], "lang:zh -filter:retweets -filter:replies min_faves:5")
        self.assertNotEqual(a[1:], b[1:])
        self.assertTrue(cli._scope_matches(BODY, "singer", s))
        self.assertFalse(cli._scope_matches("ordinary text https://example.com/电影", "singer", s))
        self.assertFalse(
            cli._scope_matches(BODY, "singer", validate_tracker(config()["x_tracking"]))
        )

    def test_unlisted_chinese_event_passes_strict_snapshot_but_not_quality_audit(self):
        cfg = broad_config()
        reader = Reader(*[output([record(text=BODY)]) for _ in range(3)])
        report = cli._collect_cli_sample(cfg, reader, NOW)
        checked = cli.validate_cli_report(report, cfg, NOW)
        self.assertEqual(checked["status"], "sampled")
        self.assertEqual(checked["sample_count"], 1)
        self.assertTrue(checked["topics"][0]["eligible"])
        self.assertEqual(checked["ai_calls"], 0)
        old = copy.deepcopy(cfg)
        old["x_tracking"].pop("discovery_mode")
        self.assertIsNone(cli.validate_cli_report(report, old, NOW))

    def test_refresh_and_watched_account_fit_six_reads(self):
        cfg = broad_config()
        old = cli._collect_cli_sample(cfg, Reader(*[output() for _ in range(3)]), NOW)
        cfg["x_tracking"]["watch_accounts"] = ["fixture"]
        old = cli._collect_cli_sample(
            cfg, Reader(output(), output(), output(), output(attempted=2, completed=2)), NOW
        )
        later = NOW + timedelta(hours=2)
        reader = Reader(
            output([]),
            output([]),
            output([]),
            output([record(observed=later)]),
            output([], attempted=2, completed=2),
        )
        report = cli._collect_cli_sample(cfg, reader, later, previous=old)
        self.assertEqual(report["status"], "sampled")
        self.assertEqual(report["requests_attempted"], 6)
        self.assertEqual([c[0] for c in reader.calls], ["search"] * 3 + ["lookup", "user_posts"])
        self.assertIsNotNone(report["records"][0]["growth"])
        self.assertEqual(cli.validate_cli_report(report, cfg, later)["status"], "sampled")

    def test_display_export_contains_no_configuration_or_credential_payload(self):
        cfg = broad_config()
        cfg["private"] = "unused-secret"
        s = display_settings(cfg)
        self.assertEqual(s["backend"], "agent_reach")
        self.assertNotIn("private", json.dumps(s))
        self.assertNotIn("keywords", s)
        cfg["x_tracking"]["enabled"] = False
        self.assertEqual(display_settings(cfg), {"enabled": False})

    def test_shipping_profile_preserves_operational_limits(self):
        cfg = json.loads(Path("config/settings.json").read_text())
        self.assertEqual(cfg["x_tracking"]["discovery_mode"], "broad")
        self.assertEqual(cfg["x_tracking"]["agent_reach"]["max_requests"], 6)
        self.assertEqual(cfg["schedule"]["daily_target"], 10)
        self.assertEqual(cfg["schedule"]["minimum_gap_minutes"], 45)
