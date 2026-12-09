"""V2 fixtures/local SQLite only: no login, real X, AI, Buffer or production DB."""

import copy
import json
import tempfile
import unittest
from dataclasses import fields
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from xautoposter import x_cli_tracking as CLI
from xautoposter.collectors import News
from xautoposter.database import Database
from xautoposter.util import iso
from xautoposter.x_trends import validate_tracker

NOW = datetime(2026, 10, 13, 8, 17, tzinfo=UTC)
BODY = "钱包团队公开了今天的账户恢复流程，设备更换后需要重新确认备份。我关心的是普通用户能否看懂每一步，而不是公告页面做得多好看。"
LINK = "https://wallet.example/releases/recovery"


def config(enabled=True, backend="agent_reach", **options):
    return {"x_tracking": {**validate_tracker(None), "enabled": enabled, "backend": backend,
                           "keywords": ["钱包", "BTC"], "watch_accounts": [],
                           "agent_reach": {**validate_tracker(None)["agent_reach"], **options}},
            "editorial": {"blocked_terms": []}, "collection": {"max_age_hours": 18},
            "retention": {"dedup_days": 365}, "sources": [{"id": CLI.SOURCE_ID, "kind": "x_snapshot",
                 "enabled": True, "backend": "agent_reach", "allowed_domains": ["x.com"],
                 "trust": 0.9, "primary": True, "publisher": "X公开作者"}]}


def counters(**kwargs):
    return {"likes": 30, "reposts": 3, "replies": 2, "quotes": 1, "views": None, **kwargs}


def record(post_id="12345", author_id="22222", handle="fixture", *, text=BODY, created=None,
           observed=NOW, metrics=None, **extra):
    return {"id": post_id, "url": "https://x.com/i/web/status/" + post_id, "text": text,
            "author_id": author_id, "author_handle": handle, "author_name": "测试公开作者",
            "created_at": iso(created or NOW - timedelta(hours=1)), "observed_at": iso(observed),
            "lang": None, "metrics": counters() if metrics is None else metrics,
            "context_complete": True, "context_reason": "", "evidence_scope": "public_statement_only",
            "source_backend": "twitter-cli", "is_reply": False, "is_quote": False,
            "observations": [], **extra}


def output(records=None, *, status="ok", reason="", attempted=1, completed=1, discoveries=None, **extra):
    return {"records": [record()] if records is None else records, "discoveries": discoveries or [],
            "status": status, "reason": reason, "requests_attempted": attempted,
            "requests_completed": completed, "filter_counts": {}, **extra}


class Reader:
    def __init__(self, *outputs, doctor=None):
        self.outputs = list(outputs or [output()])
        self.calls = []
        self.connection = doctor or {"status": "unavailable", "reason": "", "installed": True,
            "version": "0.8.6", "supported_version": "0.8.6", "available": True,
            "credential_present": True, "online_verified": False, "browser_credentials_accessed": False}

    def doctor(self):
        return copy.deepcopy(self.connection)

    def _read(self, kind, target, **kwargs):
        self.calls.append((kind, target, kwargs))
        if not self.outputs:
            raise AssertionError("Unexpected reader request")
        result = self.outputs.pop(0)
        if isinstance(result, BaseException):
            raise result
        return copy.deepcopy(result)

    def search(self, target, **kwargs):
        return self._read("search", target, **kwargs)

    def user_posts(self, target, **kwargs):
        return self._read("user_posts", target, **kwargs)

    def lookup(self, target, **kwargs):
        return self._read("lookup", target, **kwargs)


class NoAccess:
    def __getattr__(self, name):
        raise AssertionError("Unexpected access: " + name)


class MockDoctorFailure:
    def __call__(self):
        raise RuntimeError("external stderr must remain private")


class CLISnapshotTests(unittest.TestCase):
    def setUp(self):
        self.cfg = config()

    def collect(self, reader=None, *, now=NOW, finished=None, cfg=None, **kwargs):
        with patch.object(CLI, "now_utc", return_value=finished or now):
            return CLI.collect_cli_sample(cfg or self.cfg, reader or Reader(), now, **kwargs)

    def test_english_and_out_of_scope_hits_never_reach_candidates(self):
        samples = [record("101", text="Healthy AI boundaries and relationships", lang="en"),
                   record("102", text="今天分享我的午餐，很开心。", lang="zh"),
                   record("103", text="今天有一个paid更新 https://example.ai/钱包", lang="zh")]
        cfg = copy.deepcopy(self.cfg)
        cfg["x_tracking"]["keywords"] = ["AI", "钱包"]
        report = self.collect(Reader(output(samples)), cfg=cfg)
        self.assertEqual(report["records"], [])
        self.assertEqual(report["filter_counts"].get("non_chinese"), 1)
        self.assertEqual(report["filter_counts"].get("outside_scope"), 2)
        self.assertEqual(CLI.cli_report_to_news(report, cfg, NOW), ([], {}))

    def test_search_likes_threshold_is_configurable_and_validated(self):
        cfg = config(search_min_likes=0)
        self.assertNotIn("min_faves:", CLI._query(CLI._settings(cfg)))
        cfg = config(search_min_likes=12)
        self.assertIn("min_faves:12", CLI._query(CLI._settings(cfg)))
        for value in (-1, 1001, True, "5"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                CLI._settings(config(search_min_likes=value))

    def test_watched_chinese_original_can_match_without_keyword(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["x_tracking"]["watch_accounts"] = ["FiXtUrE"]
        report = self.collect(Reader(output([record(text="今天分享了新作品的完整制作经过，希望大家看懂其中的设计思路。")]), output([])), cfg=cfg)
        self.assertEqual(report["sample_count"], 1)
        self.assertIsNone(report["records"][0]["lang"])

    def test_broad_keywords_are_split_without_exceeding_request_budget(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["x_tracking"]["keywords"] = ["钱包", "比特币", "以太坊", "币圈", "创作者", "博主", "游戏", "AI"]
        reader = Reader(output([]), output([]))
        report = self.collect(reader, cfg=cfg)
        self.assertEqual(len(reader.calls), 2)
        self.assertTrue(all("lang:zh" in call[1] and "min_faves:5" in call[1] for call in reader.calls))
        self.assertIn('"钱包"', reader.calls[0][1])
        self.assertNotIn('"AI"', reader.calls[0][1])
        self.assertIn('"AI"', reader.calls[1][1])
        self.assertEqual(report["requests_attempted"], 2)
        cfg["x_tracking"]["agent_reach"]["max_requests"] = 1
        reader = Reader(output([]))
        report = self.collect(reader, cfg=cfg)
        self.assertEqual(len(reader.calls), 1)
        self.assertEqual(report["requests_attempted"], 1)

    def test_watched_english_original_reaches_news_without_translation_or_identity_change(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["x_tracking"]["watch_accounts"] = ["SaMa"]
        body = "We have released a fictional new tool for reviewing draft documents."
        original = record("101", text=body, lang="en", author_handle="sama", author_name="Sam Altman")
        original["url"] = "https://x.com/sama/status/101"
        report = self.collect(Reader(output([]), output([original], attempted=2, completed=2)), cfg=cfg)
        self.assertEqual(report["sample_count"], 1)
        self.assertEqual(report["records"][0]["text"], body)
        self.assertEqual(report["records"][0]["lang"], "en")
        self.assertEqual(CLI.validate_cli_report(report, cfg, NOW), report)
        news, context = CLI.cli_report_to_news(report, cfg, NOW)
        self.assertEqual(len(news), 1)
        self.assertIn(body, news[0]["summary"])
        self.assertEqual(context[news[0]["id"]]["author_handle"], "sama")

    def test_english_exception_requires_exact_watched_author_and_keeps_exclusions(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["x_tracking"]["watch_accounts"] = ["sama"]
        samples = [record("101", text="Sam Altman says this AI product is new today.",
                          lang="en", author_name="Sam Altman"),
                   record("102", text="A political election announcement from the president.",
                          lang="en", author_handle="sama", url="https://x.com/sama/status/102"),
                   record("103", text="A fictional AI announcement with incomplete context...",
                          lang="en", author_handle="sama", url="https://x.com/sama/status/103")]
        report = self.collect(Reader(output(samples), output([])), cfg=cfg)
        self.assertEqual(report["filter_counts"].get("non_chinese"), 1)
        self.assertEqual(report["filter_counts"].get("editorial_excluded"), 1)
        self.assertEqual(CLI.cli_report_to_news(report, cfg, NOW), ([], {}))

    def test_four_searches_leave_two_reads_for_the_watched_account(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["x_tracking"]["keywords"] = ["keyword" + str(i) for i in range(19)]
        cfg["x_tracking"]["watch_accounts"] = ["sama"]
        reader = Reader(*([output([])] * 4), output([], attempted=2, completed=2))
        report = self.collect(reader, cfg=cfg)
        self.assertEqual([c[0] for c in reader.calls], ["search"] * 4 + ["user_posts"])
        self.assertEqual(reader.calls[-1][1], "sama")
        self.assertEqual(report["requests_attempted"], 6)
        self.assertEqual(report["status"], "sampled")

    def test_genuine_standard_candidate_and_exact_whitelist(self):
        report = self.collect()
        self.assertEqual(report["status"], "sampled")
        self.assertEqual(set(report), CLI.CLI_REPORT_FIELDS)
        self.assertEqual(set(report["records"][0]), CLI.CLI_RECORD_FIELDS)
        self.assertEqual(CLI.validate_cli_report(report, self.cfg, NOW), report)
        news, context = CLI.cli_report_to_news(report, self.cfg, NOW)
        self.assertEqual(set(news[0]), {field.name for field in fields(News)})
        self.assertIn(BODY, news[0]["summary"])
        self.assertEqual(context[news[0]["id"]]["full_text"], BODY)
        self.assertEqual(context[news[0]["id"]]["hotspot_topic_id"], report["topics"][0]["topic_id"])
        self.assertIn("不是独立事实核验", news[0]["summary"])
        self.assertEqual(report["ai_calls"], 0)
        self.assertEqual(report["publication_calls"], 0)

    def test_disabled_official_backend_never_accesses_reader(self):
        for cfg in (config(False), config(True, "official_api")):
            with self.subTest(cfg=cfg["x_tracking"]):
                self.assertEqual(self.collect(NoAccess(), cfg=cfg)["status"], "disabled")

    def test_manual_preview_virtual_backend_does_not_mutate_or_feed_production(self):
        cfg = config(False, "official_api")
        before = copy.deepcopy(cfg)
        report = self.collect(cfg=cfg, manual_preview=True)
        self.assertEqual(report["status"], "sampled")
        self.assertEqual(cfg, before)
        self.assertIsNone(CLI.validate_cli_report(report, cfg, NOW))
        self.assertEqual(CLI.validate_cli_report(report, cfg, NOW, allow_manual=True), report)
        self.assertEqual(CLI.public_cli_report(report, cfg, NOW)["status"], "sampled")
        self.assertEqual(CLI.cli_report_to_news(report, config(), NOW), ([], {}))

    def test_missing_credentials_is_keyless_and_no_search(self):
        reader = Reader(doctor={"status": "missing_credentials", "reason": "explicit_credentials_required"})
        report = self.collect(reader)
        self.assertEqual(report["status"], "missing_credentials")
        self.assertEqual(reader.calls, [])
        self.assertEqual(report["requests_attempted"], 0)
        self.assertEqual(CLI.validate_cli_report(report, self.cfg, NOW), report)

    def test_manual_latest_attempt_survives_later_get_without_saved_success(self):
        cfg = config(False, "official_api")
        reader = Reader(doctor={"status": "missing_credentials", "reason": "explicit_credentials_required"})
        attempt = self.collect(reader, cfg=cfg, manual_preview=True)
        public = CLI.public_cli_report(None, cfg, NOW + timedelta(seconds=1), latest_attempt=attempt)
        self.assertEqual(public["status"], "missing_credentials")
        self.assertTrue(public["manual_preview"])
        self.assertEqual(public["connection"]["status"], "missing_credentials")
        self.assertEqual(public["connection"]["checked_at"], iso(NOW))
        self.assertEqual(public["checked_at"], iso(NOW))
        self.assertEqual(public["records"], [])
        self.assertEqual(reader.calls, [])

    def test_backend_unavailable_no_network(self):
        reader = Reader(doctor={"status": "unavailable", "reason": "backend_not_installed"})
        report = self.collect(reader)
        self.assertEqual(report["status"], "connection_unavailable")
        self.assertEqual(reader.calls, [])

    def test_empty_confirmed_search_is_valid_success(self):
        report = self.collect(Reader(output([])))
        self.assertEqual(report["status"], "sampled")
        self.assertEqual(report["records"], [])
        self.assertEqual(report["topics"], [])
        self.assertEqual(CLI.validate_cli_report(report, self.cfg, NOW), report)
        self.assertEqual(CLI.cli_report_to_news(report, self.cfg, NOW), ([], {}))

    def test_missing_metrics_and_language_are_preserved_not_filled(self):
        raw = record(author_id=None, metrics={key: None for key in CLI.METRIC_KEYS})
        report = self.collect(Reader(output([raw])))
        row = report["records"][0]
        self.assertIsNone(row["author_id"])
        self.assertIsNone(row["lang"])
        self.assertTrue(all(value is None for value in row["metrics"].values()))
        self.assertIsNone(row["total_interactions"])
        self.assertIsNone(row["growth"])
        self.assertEqual(len(CLI.cli_report_to_news(report, self.cfg, NOW)[0]), 1)

    def test_two_complete_originals_per_event_even_when_metrics_absent(self):
        raw = [record(text=BODY + " " + LINK), record("67890", "33333", "another",
            text="钱包账户恢复说明还有几个用户需要注意的地方。我希望帮助页面解释异常状态，而不是把步骤写成一句技术口号。 " + LINK,
            metrics={key: None for key in CLI.METRIC_KEYS})]
        report = self.collect(Reader(output(raw)))
        self.assertEqual(report["sample_count"], 2)
        self.assertEqual(len(report["topics"]), 1)
        news, contexts = CLI.cli_report_to_news(report, self.cfg, NOW)
        self.assertEqual(len(news), 2)
        self.assertEqual(len({c["hotspot_topic_id"] for c in contexts.values()}), 1)
        self.assertEqual({c["full_text"] for c in contexts.values()}, {r["text"] for r in raw})

    def test_missing_actual_date_or_identity_has_no_candidate(self):
        changes = [{"created_at": None}, {"observed_at": None}, {"author_id": None, "author_handle": None},
                   {"created_at": "2026-10-13"}, {"created_at": iso(NOW + timedelta(hours=1))}]
        for change in changes:
            with self.subTest(change=change):
                report = self.collect(Reader(output([record(**change)])))
                self.assertEqual(report["records"], [])
                self.assertEqual(CLI.cli_report_to_news(report, self.cfg, NOW), ([], {}))

    def test_true_record_times_and_actual_finish_are_retained(self):
        observed = NOW + timedelta(seconds=3)
        finished = NOW + timedelta(seconds=5)
        report = self.collect(Reader(output([record(observed=observed)])), finished=finished)
        self.assertEqual(report["records"][0]["observed_at"], iso(observed))
        self.assertEqual(report["observed_at"], iso(observed))
        self.assertEqual(report["checked_at"], iso(finished))
        self.assertEqual(CLI.validate_cli_report(report, self.cfg, finished), report)
        self.assertIsNone(CLI.validate_cli_report(report, self.cfg, NOW))

    def test_author_handle_original_url_is_bound_to_actual_identity(self):
        good = self.collect(Reader(output([record(url="https://x.com/FIXTURE/status/12345")])))
        self.assertEqual(good["sample_count"], 1)
        wrong = self.collect(Reader(output([record(url="https://x.com/other/status/12345")])))
        self.assertEqual(wrong["records"], [])
        self.assertEqual(CLI.cli_report_to_news(wrong, self.cfg, NOW), ([], {}))
        forged = copy.deepcopy(good)
        forged["records"][0]["url"] = "https://x.com/other/status/12345"
        self.assertIsNone(CLI.validate_cli_report(forged, self.cfg, NOW))

    def test_political_sensitive_ads_and_referenced_posts_are_filtered(self):
        samples = [record(text=BODY + " 总统选举"), record(text=BODY + " 邀请码返佣"),
                   record(text=BODY + " " + "sk-" + "proj-unissuedfixture9999999"), record(is_reply=True), record(is_quote=True)]
        for raw in samples:
            with self.subTest(raw=raw):
                report = self.collect(Reader(output([raw])))
                self.assertEqual(report["sample_count"], 0)
                self.assertTrue(report["filter_counts"])
                self.assertNotIn(raw["text"], json.dumps(report, ensure_ascii=False))

    def test_truncated_original_can_be_viewed_but_never_used(self):
        report = self.collect(Reader(output([record(text=BODY + "…")])))
        self.assertFalse(report["records"][0]["context_complete"])
        self.assertEqual(CLI.cli_report_to_news(report, self.cfg, NOW), ([], {}))

    def test_real_two_round_metrics_growth_and_recomputed_baseline(self):
        first = self.collect()
        later = NOW + timedelta(hours=2)
        second = self.collect(Reader(output([record(observed=later, metrics=counters(likes=90))])),
                              now=later, previous=first)
        self.assertEqual(second["records"][0]["velocity_per_hour"], 30)
        self.assertIsNone(second["records"][0]["growth"]["deltas"]["views"])
        self.assertEqual(len(second["records"][0]["observations"]), 2)
        self.assertEqual(CLI.validate_cli_report(second, self.cfg, later), second)
        self.assertNotIn("baseline", second["baseline"])

    def test_search_account_rotation_and_bounded_known_post_refresh(self):
        first = self.collect()
        later = NOW + timedelta(hours=2)
        cfg = copy.deepcopy(self.cfg)
        cfg["x_tracking"]["watch_accounts"] = ["watch_one", "watch_two"]
        # A matching scope is necessary for a real baseline.
        first = self.collect(Reader(output(), output([])), cfg=cfg)
        reader = Reader(output([]), output([]), output([record(observed=later, metrics=counters(likes=90))]))
        second = self.collect(reader, now=later, cfg=cfg, previous=first)
        self.assertEqual([call[0] for call in reader.calls], ["search", "user_posts", "lookup"])
        self.assertEqual(reader.calls[-1][1], ["12345"])
        self.assertNotIn(BODY, reader.calls[0][1])
        self.assertLessEqual(second["requests_attempted"], 6)
        self.assertEqual(second["sample_count"], 1)
        self.assertEqual(CLI.validate_cli_report(second, cfg, later), second)

    def test_one_request_budget_does_not_run_account_or_refresh(self):
        cfg = config(max_requests=1)
        cfg["x_tracking"]["watch_accounts"] = ["watched"]
        reader = Reader()
        report = self.collect(reader, cfg=cfg)
        self.assertEqual(len(reader.calls), 1)
        self.assertEqual(report["requests_attempted"], 1)
        self.assertTrue(report["partial_sample"])

    def test_remaining_one_request_skips_two_request_account_without_losing_search(self):
        cfg = config(max_requests=2)
        cfg["x_tracking"]["watch_accounts"] = ["watched"]
        reader = Reader()
        report = self.collect(reader, cfg=cfg)
        self.assertEqual(report["status"], "sampled")
        self.assertEqual(report["sample_count"], 1)
        self.assertEqual([call[0] for call in reader.calls], ["search"])
        self.assertTrue(report["partial_sample"])

    def test_broken_reader_shape_and_resource_overrun_fail_closed(self):
        missing = output()
        del missing["records"][0]["metrics"]
        for raw in (missing, output(["unexpected record shape"]), output(attempted=7, completed=7),
                    output(completed=2), {"records": []}, output([] , attempted=0, completed=0)):
            with self.subTest(raw=raw):
                report = self.collect(Reader(raw))
                self.assertEqual(report["status"], "failed")
                self.assertEqual(report["records"], [])
                self.assertEqual(report["topics"], [])
                self.assertLessEqual(report["requests_attempted"], report["max_requests"])

    def test_real_handle_alias_does_not_double_sample_author_count(self):
        raws = [record(text=BODY + " " + LINK), record("67890", None, "FIXTURE",
            text="钱包恢复时的备份步骤必须解释清楚，否则用户换手机还会遇到同一个理解问题。我希望每一步都有明确的异常提示。 " + LINK)]
        report = self.collect(Reader(output(raws)))
        self.assertEqual(report["sample_author_count"], 1)
        self.assertEqual(report["topics"][0]["independent_authors"], 1)
        self.assertEqual(CLI.validate_cli_report(report, self.cfg, NOW), report)

    def test_expired_success_cannot_be_restored_by_new_failure(self):
        first = self.collect()
        later = NOW + timedelta(hours=4)
        failure = self.collect(Reader(output([], status="timeout", reason="timeout", completed=0)), now=later)
        public = CLI.public_cli_report(first, self.cfg, later, latest_attempt=failure)
        self.assertEqual(public["status"], "expired")
        self.assertEqual(public["records"], [])
        self.assertEqual(public["topics"], [])
        self.assertEqual(public["connection"]["status"], "timeout")

    def test_rate_limit_timeout_auth_and_exception_never_expose_raw_error(self):
        secret = "do-not-publish-child-stderr-or-session-credentials"
        for response in (output([], status="rate_limited", reason="rate_limited", completed=0),
                         output([], status="timeout", reason="timeout", completed=0),
                         output([], status="unavailable", reason="authentication_failed", completed=0),
                         RuntimeError(secret), output([], status="error", reason=secret)):
            with self.subTest(response=type(response).__name__):
                report = self.collect(Reader(response), finished=NOW + timedelta(seconds=4))
                self.assertEqual(report["status"], "failed")
                self.assertEqual(report["records"], [])
                self.assertNotIn(secret, json.dumps(report))
                self.assertEqual(report["checked_at"], iso(NOW + timedelta(seconds=4)))

    def test_index_discoveries_are_labeled_and_never_news(self):
        discovery = {"id": "12345", "url": "https://x.com/fixture/status/12345",
            "indexed_title": "钱包公开动态", "indexed_text": "第三方摘要不能当原文",
            "indexed_published_at": "today", "source_backend": "Exa public web index",
            "context_complete": False, "eligible_for_generation": False, "reason": "index_discovery_only"}
        reader = Reader(output([], status="unavailable", reason="network_error", attempted=2, completed=1,
                               discoveries=[discovery], index_status="ok"))
        report = self.collect(reader)
        self.assertEqual(report["status"], "discovery_only")
        self.assertEqual(report["records"], [])
        self.assertEqual(report["discoveries"][0]["evidence_scope"], "index_discovery_only")
        self.assertNotIn("indexed_text", json.dumps(report))
        self.assertEqual(CLI.validate_cli_report(report, self.cfg, NOW), report)
        self.assertEqual(CLI.cli_report_to_news(report, self.cfg, NOW), ([], {}))

    def test_forged_extra_fields_metrics_scores_topics_growth_and_origins_rejected(self):
        original = self.collect()
        mutations = [lambda r: r.update(token="bad"), lambda r: r["records"][0].update(url="https://evil.example/x"),
                     lambda r: r["records"][0].update(score=100),
                     lambda r: r["records"][0].update(velocity_per_hour=999),
                     lambda r: r["topics"][0].update(score=100),
                     lambda r: r["topics"][0]["signals"].append("verified_platform_hot_list"),
                     lambda r: r.update(ai_calls=1), lambda r: r.update(sample_is_exhaustive=True),
                     lambda r: r["connection"].update(browser_credentials_accessed=True),
                     lambda r: r.update(config_fingerprint="different")]
        for change in mutations:
            broken = copy.deepcopy(original)
            change(broken)
            with self.subTest(change=change):
                self.assertIsNone(CLI.validate_cli_report(broken, self.cfg, NOW))
                self.assertEqual(CLI.public_cli_report(broken, self.cfg, NOW)["records"], [])

    def test_boolean_derived_values_and_unverified_connection_cannot_be_trusted(self):
        original = self.collect()
        for change in (lambda r: r["topics"][0]["score_components"].update(independent_discussion=False),
                       lambda r: r["topics"][0].update(eligible=1),
                       lambda r: r["connection"].update(online_verified=False),
                       lambda r: r["connection"].update(credential_present=False)):
            broken = copy.deepcopy(original)
            change(broken)
            self.assertIsNone(CLI.validate_cli_report(broken, self.cfg, NOW))

    def test_baseline_has_no_unverifiable_saved_scores_or_nested_reports(self):
        first = self.collect()
        later = NOW + timedelta(hours=2)
        second = self.collect(Reader(output([record(observed=later)])), now=later, previous=first)
        baseline = second["baseline"]
        self.assertEqual(set(baseline), {"observed_at", "records", "topics"})
        self.assertNotIn("score", baseline["records"][0])
        self.assertEqual(set(baseline["records"][0]), CLI.BASELINE_RECORD_FIELDS)
        self.assertEqual(CLI.validate_cli_report(second, self.cfg, later), second)
        broken = copy.deepcopy(second)
        broken["baseline"]["records"][0]["score"] = 999
        self.assertIsNone(CLI.validate_cli_report(broken, self.cfg, later))

    def test_saved_report_expiry_and_both_production_gates(self):
        report = self.collect()
        self.assertEqual(CLI.public_cli_report(report, self.cfg, NOW + timedelta(hours=4))["status"], "expired")
        self.assertEqual(CLI.cli_report_to_news(report, self.cfg, NOW + timedelta(hours=4)), ([], {}))
        for cfg in (config(False), config(True, "official_api")):
            self.assertEqual(CLI.cli_report_to_news(report, cfg, NOW), ([], {}))
        for changes in ({"enabled": False}, {"backend": "official_api"}, {"kind": "json"}):
            cfg = copy.deepcopy(self.cfg)
            cfg["sources"][0].update(changes)
            self.assertEqual(CLI.cli_report_to_news(report, cfg, NOW), ([], {}))

    def test_latest_failure_retains_successful_public_observations(self):
        first = self.collect()
        failure = self.collect(Reader(output([], status="rate_limited", reason="rate_limited", completed=0)),
                               now=NOW + timedelta(minutes=5))
        public = CLI.public_cli_report(first, self.cfg, NOW + timedelta(minutes=5), latest_attempt=failure)
        self.assertEqual(public["status"], "failed")
        self.assertEqual(len(public["records"]), 1)
        self.assertEqual(public["last_success_at"], first["observed_at"])
        self.assertEqual(public["latest_attempt"]["status"], "failed")
        self.assertEqual(public["latest_attempt"]["reason"], "rate_limited")

    def test_already_discussed_history_blocks_candidate(self):
        first = self.collect()
        topic_id = first["topics"][0]["topic_id"]
        report = self.collect(discussed_topics=[topic_id])
        self.assertEqual(report["topics"][0]["tracking_state"], "already_discussed")
        self.assertEqual(CLI.cli_report_to_news(report, self.cfg, NOW), ([], {}))


class DurableCLISnapshotTests(unittest.TestCase):
    def setUp(self):
        self.cfg = config()
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database("sqlite:///" + str(Path(self.temp.name) / "fixture.db"), initialize=True)

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def run_sample(self, reader=None, *, now=NOW, finished=None, run_id="fixture"):
        with patch.object(CLI, "now_utc", return_value=finished or now):
            return CLI.run_cli_tracking(self.cfg, self.db, reader or Reader(), now, run_id=run_id)

    def test_lock_interval_bucket_duplicate_and_no_new_schema(self):
        first = self.run_sample()
        tables = {row["name"] for row in self.db.rows("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertEqual(first["status"], "sampled")
        reader = Reader()
        self.assertEqual(self.run_sample(reader, run_id="duplicate")["status"], "duplicate_sample_skipped")
        self.assertEqual(reader.calls, [])
        self.assertEqual(CLI.load_cli_snapshot(self.db, self.cfg, NOW), first)
        self.assertEqual(len(self.db.rows("SELECT * FROM runs")), 1)
        self.assertFalse(any("agent" in table or "hotspot" in table for table in tables))

    def test_disabled_does_not_open_db_but_explicit_cloud_missing_credentials_is_durable(self):
        with patch.object(CLI, "now_utc", return_value=NOW):
            self.assertEqual(CLI.run_cli_tracking(config(False), NoAccess(), NoAccess(), NOW)["status"], "disabled")
            reader = Reader(doctor={"status": "missing_credentials", "reason": "explicit_credentials_required"})
            result = CLI.run_cli_tracking(self.cfg, self.db, reader, NOW, run_id="missing")
            self.assertEqual(result["status"], "missing_credentials")
            self.assertEqual(self.db.one("SELECT status FROM runs WHERE status='x_agent_reach_failed'")["status"], "x_agent_reach_failed")
            self.assertEqual(reader.calls, [])

    def test_missing_credentials_after_success_blocks_stale_snapshot_even_same_bucket(self):
        self.run_sample()
        later = NOW + timedelta(minutes=5)
        reader = Reader(doctor={"status": "missing_credentials", "reason": "explicit_credentials_required"})
        failed = self.run_sample(reader, now=later, run_id="missing")
        self.assertEqual(failed["status"], "missing_credentials")
        self.assertIsNone(CLI.load_cli_snapshot(self.db, self.cfg, later))
        self.assertEqual(len(self.db.rows("SELECT * FROM runs")), 2)
        self.assertEqual(reader.calls, [])

    def test_doctor_exception_is_durable_failure_and_starts_cooldown(self):
        self.run_sample()
        reader = Reader()
        reader.doctor = MockDoctorFailure()
        later = NOW + timedelta(minutes=5)
        failed = self.run_sample(reader, now=later, run_id="doctor-failed")
        self.assertEqual(failed["status"], "connection_unavailable")
        self.assertEqual(self.db.one("SELECT status FROM runs WHERE status='x_agent_reach_failed'")["status"], "x_agent_reach_failed")
        self.assertIsNone(CLI.load_cli_snapshot(self.db, self.cfg, later))
        self.assertEqual(self.run_sample(now=later + timedelta(minutes=1), run_id="cooldown")["status"], "cooldown_active")
        self.assertEqual(reader.calls, [])

    def test_failure_cooldown_does_not_delete_success_or_old_history(self):
        first = self.run_sample()
        later = NOW + timedelta(hours=2)
        failed = self.run_sample(Reader(output([], status="rate_limited", reason="rate_limited", completed=0)),
                                 now=later, finished=later + timedelta(seconds=5), run_id="failure")
        self.assertEqual(failed["checked_at"], iso(later + timedelta(seconds=5)))
        cooldown = self.run_sample(now=later + timedelta(minutes=1), run_id="cooldown")
        self.assertEqual(cooldown["status"], "cooldown_active")
        self.assertEqual(len(self.db.rows("SELECT * FROM runs")), 2)
        self.assertIsNone(CLI.load_cli_snapshot(self.db, self.cfg, later + timedelta(minutes=1)))
        preserved = json.loads(self.db.one("SELECT stats_json FROM runs WHERE id='fixture'")["stats_json"])["x_trends"]
        self.assertEqual(preserved, first)
        self.assertEqual(self.db.paused()["paused"], 1)

    def test_fresh_current_published_history_recomputes_saved_topics(self):
        first = self.run_sample()
        topic_id = first["topics"][0]["topic_id"]
        self.db.execute("INSERT INTO topics(id,label,created_at) VALUES(?,?,?)", ("post-topic", "fixture", iso(NOW)))
        self.db.execute("INSERT INTO posts(id,topic_id,text,text_hash,evidence_json,quality_score,value_score,generated_at,expires_at,status,updated_at,run_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        ("post-id", "post-topic", "fixture body", "fixture hash", json.dumps({"hotspot_topic_ids": [topic_id]}),
                         90, 90, iso(NOW), iso(NOW + timedelta(hours=2)), "published", iso(NOW), "fixture"))
        current = CLI.load_cli_snapshot(self.db, self.cfg, NOW)
        self.assertTrue(current["topics"][0]["history_match"])
        self.assertEqual(CLI.cli_report_to_news(current, self.cfg, NOW), ([], {}))
        self.assertEqual(CLI.validate_cli_report(current, self.cfg, NOW), current)
        original = json.loads(self.db.one("SELECT stats_json FROM runs WHERE id='fixture'")["stats_json"])["x_trends"]
        self.assertFalse(original["topics"][0]["history_match"])

    def test_real_start_observed_finish_order_survives_runner_restart(self):
        observed, finished = NOW + timedelta(seconds=3), NOW + timedelta(seconds=5)
        result = self.run_sample(Reader(output([record(observed=observed)])), finished=finished)
        stored = self.db.one("SELECT started_at,finished_at FROM runs WHERE id='fixture'")
        self.assertEqual(stored["started_at"], iso(NOW))
        self.assertEqual(stored["finished_at"], iso(finished))
        self.assertEqual(CLI.load_cli_snapshot(self.db, self.cfg, finished), result)

    def test_safe_sampling_after_cooldown_uses_preserved_real_baseline(self):
        first = self.run_sample()
        failed_at = NOW + timedelta(hours=2)
        self.run_sample(Reader(output([], status="timeout", reason="timeout", completed=0)),
                        now=failed_at, run_id="failure")
        self.assertIsNone(CLI.load_cli_snapshot(self.db, self.cfg, failed_at))
        later = NOW + timedelta(hours=4)
        second = self.run_sample(Reader(output([record(observed=later, metrics=counters(likes=110))])),
                                 now=later, run_id="recovered")
        self.assertEqual(second["status"], "sampled")
        self.assertEqual(second["baseline"]["observed_at"], first["observed_at"])
        self.assertEqual(second["records"][0]["velocity_per_hour"], 20)
        self.assertEqual(CLI.load_cli_snapshot(self.db, self.cfg, later), second)
        self.assertEqual(self.db.paused()["paused"], 1)

    def test_fail_recover_fail_same_interval_and_reused_external_run_id_remains_blocked(self):
        self.cfg["x_tracking"]["agent_reach"].update(interval_minutes=1440, failure_cooldown_minutes=60)
        def missing():
            return Reader(doctor={"status": "missing_credentials", "reason": "explicit_credentials_required"})
        first = self.run_sample(missing(), now=NOW, run_id="same-external-run")
        self.assertEqual(first["status"], "missing_credentials")
        recovered_at = NOW + timedelta(minutes=70)
        good = self.run_sample(Reader(output([record(observed=recovered_at)])), now=recovered_at,
                               run_id="same-external-run")
        self.assertEqual(good["status"], "sampled")
        self.assertIsNotNone(CLI.load_cli_snapshot(self.db, self.cfg, recovered_at))
        failed_at = NOW + timedelta(minutes=85)
        failed = self.run_sample(missing(), now=failed_at, run_id="same-external-run")
        self.assertEqual(failed["status"], "missing_credentials")
        self.assertIsNone(CLI.load_cli_snapshot(self.db, self.cfg, failed_at))
        failures = self.db.rows("SELECT * FROM runs WHERE status='x_agent_reach_failed'")
        self.assertEqual(len(failures), 2)
        self.assertEqual(len({row["id"] for row in failures}), 2)
        self.assertEqual(max(row["finished_at"] for row in failures), iso(failed_at))


if __name__ == "__main__":
    unittest.main()
