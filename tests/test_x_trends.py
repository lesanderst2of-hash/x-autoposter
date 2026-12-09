"""X tracking uses fake API responses and local temporary databases only."""

import copy
import json
import tempfile
import unittest
from dataclasses import fields
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from xautoposter import x_trends as TRACKER
from xautoposter.collectors import News
from xautoposter.database import Database
from xautoposter.transport import RemoteError
from xautoposter.util import iso

NOW = datetime(2026, 10, 12, 8, 17, tzinfo=UTC)
KEY = "unissued-X-read-fixture-token"
BODY = "钱包由自己保管和卡业务的数据安全是两个不同的问题。公开说明需要分别解释受影响范围和后续支持，我更关心修复细节。"
FULL = BODY + "\n" + "产品继续增长时也应把支持受影响用户的具体进展说清楚。" * 20


def config(enabled=True):
    return {"x_tracking": {**copy.deepcopy(TRACKER.DEFAULT_TRACKER), "enabled": enabled},
            "editorial": {"blocked_terms": []}, "collection": {"max_age_hours": 18}}


def tweet(post_id="12345", author_id="22222", *, text=BODY, created=NOW - timedelta(hours=1),
          likes=30, reposts=3, replies=2, quotes=1, views=1000):
    return {"id": post_id, "author_id": author_id, "text": text, "lang": "zh",
            "created_at": iso(created), "public_metrics": {"like_count": likes, "retweet_count": reposts,
            "reply_count": replies, "quote_count": quotes, "impression_count": views}}


def response(items=None, *, users=True, more=False):
    items = [tweet()] if items is None else items
    result = {"data": copy.deepcopy(items), "meta": {"result_count": len(items)}}
    if users:
        ids = dict.fromkeys(row["author_id"] for row in items if isinstance(row, dict) and "author_id" in row)
        result["includes"] = {"users": [{"id": author_id, "username": "fixture" + str(i), "name": "公开作者"}
                                        for i, author_id in enumerate(ids)]}
    if more:
        result["meta"]["next_token"] = "opaque-pagination-not-visited"
    return result


class API:
    def __init__(self, *responses):
        self.responses = list(responses or [response()])
        self.calls = []

    def json(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if not self.responses:
            raise AssertionError("Unplanned API call")
        value = self.responses.pop(0)
        if isinstance(value, Exception):
            raise value
        return copy.deepcopy(value), {}


class NoAccess:
    def __getattr__(self, name):
        raise AssertionError("Unexpected access: " + name)


class TrackerConfigTests(unittest.TestCase):
    def test_missing_optional_section_is_disabled(self):
        defaults = TRACKER.validate_tracker(None)
        self.assertFalse(defaults["enabled"])
        defaults["keywords"].append("changed")
        self.assertNotIn("changed", TRACKER.DEFAULT_TRACKER["keywords"])

    def test_query_literals_and_language_filters(self):
        settings = TRACKER.validate_tracker({"keywords": ["比特币", "互联网 趣事"], "watch_accounts": ["fixture"]})
        query = TRACKER.build_query(settings)
        self.assertIn('("比特币" OR "互联网 趣事" OR from:fixture)', query)
        self.assertIn("(lang:zh-CN OR lang:zh-TW)", query)
        self.assertNotIn("lang:zh ", query)
        for term in ("-is:retweet", "-is:reply", "-is:quote"):
            self.assertIn(term, query)

    def test_account_only_query(self):
        query = TRACKER.build_query({"keywords": [], "watch_accounts": ["account_one", "Another"]})
        self.assertIn("(from:account_one OR from:Another)", query)

    def test_invalid_config_types_limits_and_operators(self):
        cases = [{"enabled": 1}, {"scope": ""}, {"scope": "x" * 201}, {"keywords": "BTC"},
                 {"keywords": ["x" * 41]}, {"keywords": ["hello:world"]}, {"keywords": ['x" OR is:reply']},
                 {"keywords": ["(BTC)"]}, {"keywords": ["x\ny"]}, {"keywords": ["x", "x"]},
                 {"keywords": [], "watch_accounts": []}, {"watch_accounts": ["@fixture"]},
                 {"watch_accounts": ["a" * 16]}, {"watch_accounts": ["x", "X"]}, {"watch_accounts": [123]},
                 {"max_results": 9}, {"max_results": 101}, {"max_results": True}, {"lookback_hours": 169},
                 {"max_snapshot_age_hours": 0}, {"min_interactions": 0}, {"min_interactions": False},
                 {"min_velocity_per_hour": float("nan")}, {"minimum_sample_minutes": 9},
                 {"token": KEY}, {"url": "https://evil.example"}]
        for settings in cases:
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                TRACKER.validate_tracker(settings)

    def test_combined_query_limit(self):
        with self.assertRaises(ValueError):
            TRACKER.validate_tracker({"keywords": [str(i) + "x" * 35 for i in range(20)]})

    def test_no_api_or_database_access_when_disabled_or_key_missing(self):
        for cfg, key, status in ((config(False), KEY, "disabled"), (config(), None, "missing_credentials")):
            with self.subTest(status=status):
                self.assertEqual(TRACKER.collect_sample(cfg, NoAccess(), key, NOW)["status"], status)
                self.assertEqual(TRACKER.run_tracking(cfg, NoAccess(), NoAccess(), key, NOW)["status"], status)

    def test_invalid_key_and_naive_clock_are_rejected_before_access(self):
        for key in ("has whitespace", "line\r\nvalue", 123):
            with self.subTest(key=key), self.assertRaises(ValueError):
                TRACKER.run_tracking(config(), NoAccess(), NoAccess(), key, NOW)
        with self.assertRaises(ValueError):
            TRACKER.collect_sample(config(), NoAccess(), KEY, NOW.replace(tzinfo=None))


class SampleBase(unittest.TestCase):
    def setUp(self):
        self.cfg = config()

    def sample(self, *values, now=NOW, previous=None, cfg=None):
        api = API(*values)
        result = TRACKER.collect_sample(cfg or self.cfg, api, KEY, now, previous)
        return result, api


class SampleTests(SampleBase):

    def test_first_sample_one_safe_get_no_pagination(self):
        report, api = self.sample(response(more=True))
        self.assertEqual(report["status"], "sampled")
        self.assertEqual(report["sample_count"], 1)
        self.assertEqual(report["requests_attempted"], 1)
        self.assertEqual(report["requests_completed"], 1)
        self.assertTrue(report["partial_sample"])
        self.assertFalse(report["sample_is_exhaustive"])
        self.assertEqual(len(api.calls), 1)
        url, kwargs = api.calls[0]
        parsed = urlsplit(url)
        self.assertEqual(parsed.scheme + "://" + parsed.netloc + parsed.path, TRACKER.SEARCH_URL)
        query = parse_qs(parsed.query)
        self.assertEqual(query["max_results"], ["10"])
        self.assertEqual(query["expansions"], ["author_id,attachments.media_keys"])
        self.assertIn("note_tweet", query["tweet.fields"][0])
        self.assertNotIn("next_token", query)
        self.assertNotIn(KEY, url)
        self.assertEqual(kwargs, {"headers": {"Authorization": "Bearer " + KEY}, "safe_read": True, "attempts": 1})
        self.assertNotIn(KEY, json.dumps(report))

    def test_missing_metrics_are_null_not_zero(self):
        item = tweet()
        del item["public_metrics"]["impression_count"]
        item["public_metrics"]["like_count"] = True
        report, _ = self.sample(response([item]))
        record = report["records"][0]
        self.assertIsNone(record["metrics"]["views"])
        self.assertIsNone(record["metrics"]["likes"])
        self.assertIsNone(record["total_interactions"])
        self.assertIsNone(record["growth"])
        self.assertIsNone(record["velocity_per_hour"])

    def test_full_note_text_is_preserved(self):
        item = tweet(text="短摘要… https://t.co/fixture")
        item["note_tweet"] = {"text": FULL}
        report, _ = self.sample(response([item]))
        self.assertEqual(report["records"][0]["text"], FULL)
        self.assertTrue(report["records"][0]["context_complete"])
        news, contexts = TRACKER.report_to_news(report, self.cfg, NOW)
        self.assertIn(FULL, news[0]["summary"])
        self.assertEqual(contexts[news[0]["id"]]["full_text"], FULL)

    def test_suspected_truncation_and_invalid_note_cannot_be_candidates(self):
        cases = [tweet(text=BODY + "… https://t.co/fixture"), tweet(text=BODY + "..."),
                 {**tweet(), "note_tweet": None}, {**tweet(), "note_tweet": {"text": ""}},
                 {**tweet(), "note_tweet": {"text": "x" * 25001}},
                 {**tweet(), "note_tweet": {"text": FULL, "truncated": True}}, {**tweet(), "truncated": True}]
        for item in cases:
            with self.subTest(item=item):
                report, _ = self.sample(response([item]))
                self.assertFalse(report["records"][0]["context_complete"])
                self.assertEqual(TRACKER.report_to_news(report, self.cfg, NOW), ([], {}))

    def test_normal_tco_link_is_not_assumed_truncated(self):
        report, _ = self.sample(response([tweet(text=BODY + " https://t.co/fixture")]))
        self.assertTrue(report["records"][0]["context_complete"])

    def test_quote_reply_and_retweet_context_are_excluded(self):
        for kind in ("quoted", "replied_to", "retweeted"):
            item = {**tweet(), "referenced_tweets": [{"type": kind, "id": "67890"}]}
            with self.subTest(kind=kind):
                report, _ = self.sample(response([item]))
                self.assertEqual(report["records"], [])
                self.assertEqual(report["filter_counts"], {"referenced_post": 1})

    def test_political_and_credential_like_content_are_excluded(self):
        for text in ("政治话题" + BODY, "authorization: bearer fakecredentialvalue " + BODY,
                     "sk-proj-" + "fake" * 10 + BODY):
            with self.subTest(text=text):
                report, _ = self.sample(response([tweet(text=text)]))
                self.assertEqual(report["records"], [])
                self.assertNotIn(text, json.dumps(report, ensure_ascii=False))

    def test_protected_author_is_excluded(self):
        raw = response()
        raw["includes"]["users"][0]["protected"] = True
        report, _ = self.sample(raw)
        self.assertEqual(report["records"], [])
        self.assertEqual(report["filter_counts"], {"protected_author": 1})

    def test_actual_read_credential_echo_is_never_retained(self):
        report, _ = self.sample(response([tweet(text=BODY + KEY)]))
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["reason"], "invalid_response")
        self.assertNotIn(KEY, json.dumps(report))

    def test_unknown_reference_shape_is_not_called_complete_original(self):
        for references in (None, {}, "quoted"):
            with self.subTest(references=references):
                report, _ = self.sample(response([{**tweet(), "referenced_tweets": references}]))
                self.assertEqual(report["records"], [])

    def test_date_without_timezone_future_stale_and_non_chinese_are_excluded(self):
        cases = [{**tweet(), "created_at": "2026-10-12"}, tweet(created=NOW + timedelta(seconds=1)),
                 tweet(created=NOW - timedelta(hours=19)), {**tweet(), "lang": "en"}]
        for item in cases:
            with self.subTest(item=item):
                report, _ = self.sample(response([item]))
                self.assertEqual(report["records"], [])

    def test_missing_expansion_keeps_original_id_url_and_unknown_name(self):
        report, _ = self.sample(response(users=False))
        row = report["records"][0]
        self.assertEqual(row["url"], "https://x.com/i/web/status/12345")
        self.assertIsNone(row["author_handle"])
        self.assertIsNone(row["author_name"])
        self.assertEqual(row["identity_source"], "author_id_only")

    def test_duplicate_post_and_distinct_authors_are_observed_not_event_proof(self):
        report, _ = self.sample(response([tweet(), tweet(), tweet("67890", "33333")]))
        self.assertEqual(report["sample_count"], 2)
        self.assertEqual(report["sample_author_count"], 2)
        self.assertEqual(report["filter_counts"], {"duplicate_post": 1})
        self.assertNotIn("event_author_count", report)
        self.assertIn("不是 X 全站", report["scope_notice"])

    def test_bad_response_and_api_errors_return_fixed_reason_without_raw_text(self):
        cases = [None, {}, {"data": {}}, {"data": [], "errors": [{"detail": KEY}]},
                 RemoteError(KEY, 429), RemoteError(KEY, 403), RemoteError(KEY, 500),
                 {"data": [tweet()], "includes": {"users": "not-array"}},
                 response([tweet(str(100 + i)) for i in range(11)])]
        for value in cases:
            with self.subTest(value=value):
                report, api = self.sample(value)
                self.assertEqual(report["status"], "failed")
                self.assertEqual(report["records"], [])
                self.assertNotIn(KEY, json.dumps(report))
                self.assertEqual(len(api.calls), 1)
                self.assertIn(report["reason"], TRACKER.FAILURE_REASONS)

    def test_empty_sample_has_no_zero_count_baseline_records(self):
        empty, _ = self.sample({"meta": {"result_count": 0}})
        self.assertEqual(empty["status"], "sampled")
        self.assertEqual(empty["records"], [])
        later, api = self.sample(response(), now=NOW + timedelta(hours=2), previous=empty)
        self.assertEqual(len(api.calls), 1)
        self.assertIsNone(later["records"][0]["growth"])

    def test_no_ai_or_publisher_imports(self):
        code = Path(TRACKER.__file__).read_text()
        self.assertNotIn("from .ai ", code)
        self.assertNotIn("from .buffer ", code)
        self.assertNotIn("os.environ", code)
        self.assertNotIn("CREATE TABLE", code)


class GrowthTests(SampleBase):
    def first(self):
        return self.sample(response())[0]

    def test_two_same_post_samples_measure_exact_growth_without_extra_lookup(self):
        report, api = self.sample(response([tweet(likes=50, views=1400)]), now=NOW + timedelta(hours=2), previous=self.first())
        row = report["records"][0]
        self.assertEqual(len(api.calls), 1)
        self.assertEqual(row["growth"]["interval_minutes"], 120)
        self.assertEqual(row["growth"]["interactions_delta"], 20)
        self.assertEqual(row["velocity_per_hour"], 10)
        self.assertEqual(row["growth"]["deltas"]["views"], 400)
        self.assertEqual(len(row["observations"]), 2)

    def test_lookup_refreshes_previous_hot_post_fallen_out_of_new_search(self):
        report, api = self.sample(response([tweet("98765", "33333")]), response([tweet(text=BODY + "新的公开说明。", likes=70, views=1400)], users=False),
                                  now=NOW + timedelta(hours=2), previous=self.first())
        self.assertEqual(report["status"], "sampled")
        self.assertEqual(len(api.calls), 2)
        url, kwargs = api.calls[1]
        query = parse_qs(urlsplit(url).query)
        self.assertEqual(urlsplit(url).path, "/2/tweets")
        self.assertEqual(query["ids"], ["12345"])
        self.assertEqual(query["expansions"], ["attachments.media_keys"])
        self.assertNotIn("author_id", query["expansions"][0])
        self.assertTrue(kwargs["safe_read"])
        self.assertEqual(kwargs["attempts"], 1)
        row = next(row for row in report["records"] if row["id"] == "12345")
        self.assertEqual(row["text"], BODY + "新的公开说明。")
        self.assertEqual(row["velocity_per_hour"], 20)
        self.assertEqual(row["identity_source"], "previous_sample_metadata")
        self.assertEqual(row["url"], "https://x.com/i/web/status/12345")
        self.assertEqual(report["requested_resource_bounds"], {"posts": 11, "users": 10})
        self.assertEqual(report["resources_returned"], {"posts": 2, "users": 1})

    def test_default_sample_keeps_ten_new_and_ten_refreshed_posts(self):
        initial = [tweet(str(10000 + i), str(20000 + i)) for i in range(10)]
        first = self.sample(response(initial))[0]
        new = [tweet(str(30000 + i), str(40000 + i)) for i in range(10)]
        refreshed = [tweet(str(10000 + i), str(20000 + i), likes=60, views=1200) for i in range(10)]
        report, api = self.sample(response(new), response(refreshed, users=False),
                                  now=NOW + timedelta(hours=2), previous=first)
        self.assertEqual(len(api.calls), 2)
        self.assertEqual(report["sample_count"], 20)
        self.assertEqual(report["requested_resource_bounds"], {"posts": 20, "users": 10})
        self.assertEqual(TRACKER.public_report(report, self.cfg, NOW + timedelta(hours=2))["sample_count"], 20)

    def test_refresh_never_substitutes_prior_text_or_dates_for_bad_response(self):
        cases = [response([{**tweet(), "text": None}], users=False),
                 response([{**tweet(), "author_id": "33333"}], users=False),
                 response([{**tweet(), "created_at": iso(NOW)}], users=False),
                 response([{**tweet(), "created_at": None}], users=False)]
        for raw in cases:
            with self.subTest(raw=raw):
                report, _ = self.sample(response([tweet("98765", "33333")]), raw,
                                         now=NOW + timedelta(hours=2), previous=self.first())
                self.assertFalse(any(row["id"] == "12345" for row in report["records"]))
                self.assertNotIn(BODY, json.dumps(report, ensure_ascii=False) if report["status"] == "failed" else "")

    def test_refresh_failure_fails_whole_sample_without_false_growth(self):
        report, api = self.sample(response([tweet("98765", "33333")]), RemoteError(KEY, 429),
                                  now=NOW + timedelta(hours=2), previous=self.first())
        self.assertEqual(len(api.calls), 2)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["records"], [])
        self.assertEqual(report["requests_attempted"], 2)
        self.assertEqual(report["requests_completed"], 1)
        public = TRACKER.public_report(report, self.cfg, NOW + timedelta(hours=2))
        self.assertEqual(public["status"], "failed")
        self.assertNotIn(KEY, json.dumps(public))

    def test_minimum_interval_missing_metric_and_nonmonotone_count_have_no_velocity(self):
        missing = tweet(likes=50)
        del missing["public_metrics"]["impression_count"]
        cases = [(timedelta(minutes=9), tweet(likes=50)), (timedelta(hours=2), missing),
                 (timedelta(hours=2), tweet(likes=50, views=999)), (timedelta(hours=2), tweet(likes=29))]
        for elapsed, item in cases:
            with self.subTest(elapsed=elapsed, item=item):
                report, _ = self.sample(response([item]), now=NOW + elapsed, previous=self.first())
                self.assertIsNone(report["records"][0]["growth"])
                self.assertIsNone(report["records"][0]["velocity_per_hour"])
                self.assertEqual(len(report["records"][0]["observations"]), 1)

    def test_ten_minute_boundary_is_allowed(self):
        report, _ = self.sample(response([tweet(likes=40, views=1200)]), now=NOW + timedelta(minutes=10), previous=self.first())
        self.assertEqual(report["records"][0]["velocity_per_hour"], 60)

    def test_new_post_without_baseline_has_no_velocity(self):
        report, _ = self.sample(response([tweet("98765", "33333")]), response([tweet()], users=False),
                                 now=NOW + timedelta(hours=2), previous=self.first())
        new = next(row for row in report["records"] if row["id"] == "98765")
        self.assertIsNone(new["velocity_per_hour"])

    def test_changed_scope_or_invalid_source_does_not_use_baseline(self):
        first = self.first()
        cases = [(first, {**self.cfg, "x_tracking": {**self.cfg["x_tracking"], "keywords": ["其他话题"]}}),
                 ({**first, "source": "X full trending ranking"}, self.cfg),
                 ({**first, "sample_is_exhaustive": True}, self.cfg)]
        for previous, cfg in cases:
            with self.subTest(previous=previous["source"]):
                report, api = self.sample(response([tweet(likes=60)]), now=NOW + timedelta(hours=2), previous=previous, cfg=cfg)
                self.assertEqual(len(api.calls), 1)
                self.assertIsNone(report["records"][0]["velocity_per_hour"])
                self.assertIsNone(report["baseline_observed_at"])

    def test_same_timestamp_does_not_create_self_comparison(self):
        report, _ = self.sample(response([tweet(likes=60)]), previous=self.first())
        self.assertIsNone(report["baseline_observed_at"])
        self.assertIsNone(report["records"][0]["growth"])
        self.assertEqual(TRACKER.public_report(report, self.cfg, NOW)["status"], "sampled")

    def test_older_than_24_hour_baseline_is_not_reused(self):
        cfg = config()
        cfg["x_tracking"]["lookback_hours"] = 48
        first = self.sample(response(), cfg=cfg)[0]
        report, api = self.sample(response([tweet(likes=50)]), now=NOW + timedelta(hours=25), previous=first, cfg=cfg)
        self.assertEqual(len(api.calls), 1)
        self.assertIsNone(report["records"][0]["growth"])


class CandidateAndPublicTests(SampleBase):
    def test_candidates_have_only_portable_news_fields_and_separate_context(self):
        report, _ = self.sample(response([tweet(), tweet("67890", "33333")]))
        news, contexts = TRACKER.report_to_news(report, self.cfg, NOW)
        self.assertEqual(len(news), 2)
        for item in news:
            self.assertEqual(set(item), {f.name for f in fields(News)})
            self.assertEqual(item["source_id"], "x-public-snapshot")
            self.assertEqual(item["primary_source"], 1)
            self.assertEqual(item["trust"], 0.9)
            self.assertIn("不是独立事实核验", item["summary"])
            self.assertEqual(contexts[item["id"]]["full_text"], BODY)
        self.assertNotEqual(news[0]["publisher"], news[1]["publisher"])

    def test_identity_is_stable_when_later_lookup_has_no_expansion(self):
        first, _ = self.sample(response())
        second, _ = self.sample(response([tweet("98765", "33333")]), response([tweet(likes=60, views=1200)], users=False),
                                  now=NOW + timedelta(hours=2), previous=first)
        old_news = TRACKER.report_to_news(first, self.cfg, NOW)[0][0]
        new_news = next(row for row in TRACKER.report_to_news(second, self.cfg, NOW + timedelta(hours=2))[0]
                        if row["url"].endswith("/12345"))
        self.assertEqual(old_news["id"], new_news["id"])
        self.assertEqual(old_news["url"], new_news["url"])

    def test_below_threshold_empty_short_and_expired_candidates_are_rejected(self):
        for item in (tweet(likes=1, reposts=0, replies=0, quotes=0), tweet(text="很短")):
            report, _ = self.sample(response([item]))
            self.assertEqual(TRACKER.report_to_news(report, self.cfg, NOW), ([], {}))
        report, _ = self.sample(response())
        self.assertEqual(TRACKER.report_to_news(report, self.cfg, NOW + timedelta(hours=4)), ([], {}))
        self.assertEqual(TRACKER.report_to_news(report, config(False), NOW), ([], {}))

    def test_reliable_velocity_can_qualify_below_absolute_count_threshold(self):
        first, _ = self.sample(response([tweet(likes=1, reposts=0, replies=0, quotes=0, views=1)]))
        later, _ = self.sample(response([tweet(likes=4, reposts=0, replies=0, quotes=0, views=5)]),
                                 now=NOW + timedelta(minutes=10), previous=first)
        self.assertEqual(later["records"][0]["total_interactions"], 4)
        self.assertEqual(later["records"][0]["velocity_per_hour"], 18)
        self.assertEqual(len(TRACKER.report_to_news(later, self.cfg, NOW + timedelta(minutes=10))[0]), 1)

    def test_public_statuses_truthfully_show_no_data(self):
        self.assertEqual(TRACKER.public_report(None, self.cfg, NOW)["status"], "not_sampled")
        self.assertEqual(TRACKER.public_report(None, config(False), NOW)["status"], "disabled")
        missing = TRACKER.collect_sample(self.cfg, NoAccess(), None, NOW)
        self.assertEqual(TRACKER.public_report(missing, self.cfg, NOW)["status"], "missing_credentials")
        report, _ = self.sample(response())
        expired = TRACKER.public_report(report, self.cfg, NOW + timedelta(hours=4))
        self.assertEqual(expired["status"], "expired")
        self.assertEqual(expired["records"], [])

    def test_public_report_is_whitelisted_and_rejects_forged_source_links_and_scores(self):
        report, _ = self.sample(response())
        public = TRACKER.public_report(report, self.cfg, NOW)
        self.assertNotIn("config_fingerprint", public)
        self.assertNotIn("query", public)
        self.assertEqual(public["records"][0]["text"], BODY)
        self.assertEqual(public["public_posts_created"], 0)
        mutations = [("source", "Official X global hot chart"), ("version", True), ("max_results", True),
                     ("sample_is_exhaustive", True), ("raw_error", KEY), ("path", "/private/file")]
        for field, value in mutations:
            bad = {**report, field: value}
            with self.subTest(field=field):
                result = TRACKER.public_report(bad, self.cfg, NOW)
                self.assertEqual(result["status"], "invalid_snapshot")
                self.assertEqual(result["records"], [])
                self.assertNotIn(KEY, json.dumps(result))
        for field, value in (("url", "https://evil.example/private"), ("score", 100),
                             ("text", "authorization: bearer privatefixture"), ("created_at", iso(NOW + timedelta(seconds=1))),
                             ("observed_at", iso(NOW + timedelta(seconds=1))), ("metrics", {"likes": 50})):
            bad = copy.deepcopy(report)
            bad["records"][0][field] = value
            with self.subTest(record_field=field):
                self.assertEqual(TRACKER.public_report(bad, self.cfg, NOW)["status"], "invalid_snapshot")


class PersistentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.url = "sqlite:///" + str(Path(self.temp.name) / "tracking.db")
        self.cfg = config()

    def tearDown(self):
        self.temp.cleanup()

    def db(self, initialize=False):
        return Database(self.url, initialize=initialize)

    def test_two_independent_connections_recover_actual_baseline(self):
        first_db = self.db(True)
        try:
            first = TRACKER.run_tracking(self.cfg, first_db, API(response()), KEY, NOW, "first")
            self.assertEqual(first["status"], "sampled")
            self.assertEqual(first_db.one("SELECT COUNT(*) AS n FROM news")["n"], 0)
            self.assertEqual(first_db.one("SELECT COUNT(*) AS n FROM posts")["n"], 0)
            self.assertEqual(first_db.one("SELECT COUNT(*) AS n FROM api_usage")["n"], 0)
        finally:
            first_db.close()
        second_db = self.db()
        later = NOW + timedelta(hours=2)
        try:
            self.assertEqual(TRACKER.load_snapshot(second_db, self.cfg, later), first)
            second = TRACKER.run_tracking(self.cfg, second_db, API(response([tweet(likes=60, views=1200)])), KEY, later, "second")
            self.assertEqual(second["records"][0]["velocity_per_hour"], 15)
            rows = second_db.rows("SELECT bucket,status,stats_json FROM runs ORDER BY started_at")
            self.assertTrue(all(row["bucket"].startswith("x-tracker:") for row in rows))
            self.assertTrue(all(row["status"] == "x_trends_complete" for row in rows))
            self.assertNotIn(KEY, json.dumps(rows))
            self.assertEqual(second_db.one("SELECT MAX(version) AS v FROM schema_version")["v"], 2)
        finally:
            second_db.close()

    def test_repeated_two_hour_bucket_is_skipped_before_http(self):
        db = self.db(True)
        try:
            TRACKER.run_tracking(self.cfg, db, API(response()), KEY, NOW, "first")
            result = TRACKER.run_tracking(self.cfg, db, NoAccess(), KEY, NOW + timedelta(minutes=20), "again")
            self.assertEqual(result["status"], "duplicate_sample_skipped")
            self.assertEqual(db.one("SELECT COUNT(*) AS n FROM runs")["n"], 1)
        finally:
            db.close()

    def test_failed_sample_never_replaces_successful_baseline(self):
        db = self.db(True)
        try:
            first = TRACKER.run_tracking(self.cfg, db, API(response()), KEY, NOW, "first")
            failed = TRACKER.run_tracking(self.cfg, db, API(RemoteError(KEY, 429)), KEY, NOW + timedelta(hours=2), "failed")
            self.assertEqual(failed["status"], "failed")
            self.assertEqual(TRACKER.load_snapshot(db, self.cfg, NOW + timedelta(hours=2)), first)
            self.assertEqual(db.one("SELECT status FROM runs WHERE id='failed'")["status"], "x_trends_failed")
        finally:
            db.close()

    def test_load_drops_expired_config_changed_and_malformed_snapshots(self):
        db = self.db(True)
        try:
            first = TRACKER.run_tracking(self.cfg, db, API(response()), KEY, NOW, "first")
            self.assertIsNone(TRACKER.load_snapshot(db, self.cfg, NOW + timedelta(hours=4)))
            changed = config()
            changed["x_tracking"]["keywords"] = ["别的话题"]
            self.assertIsNone(TRACKER.load_snapshot(db, changed, NOW))
            self.assertIsNone(TRACKER.load_snapshot(db, config(False), NOW))
            for raw in ("invalid-json", json.dumps({"fake": first}), json.dumps({"x_trends": {**first, "source": "X full hot chart"}})):
                db.execute("UPDATE runs SET stats_json=? WHERE id='first'", (raw,))
                self.assertIsNone(TRACKER.load_snapshot(db, self.cfg, NOW))
        finally:
            db.close()

    def test_sqlite_accepts_fixed_news_rows_without_schema_change(self):
        report = TRACKER.collect_sample(self.cfg, API(response()), KEY, NOW)
        news, contexts = TRACKER.report_to_news(report, self.cfg, NOW)
        db = self.db(True)
        try:
            db.add_news(news, NOW)
            stored = db.fresh_news(NOW - timedelta(hours=18), 10)
            self.assertEqual(len(stored), 1)
            self.assertIn(stored[0]["id"], contexts)
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
