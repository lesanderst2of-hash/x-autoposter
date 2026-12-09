"""Bounded, read-only X samples with persistent, honest growth baselines.

This is a configured search/watch sample, never an X-wide trend ranking.  The
adapter has no AI, publishing, environment, credential storage or schema code.
Actual X reads may be charged by X; configuration is disabled by default.
"""

import copy
import json
import math
import re
import uuid
from collections import Counter
from dataclasses import asdict
from datetime import UTC, timedelta
from urllib.parse import urlencode

from .collectors import News
from .editorial import news_blocked
from .media import extract_x_media, normalize_media, sanitize_report_media
from .security import sensitive
from .transport import RemoteError
from .util import digest, iso, normalize, parse_date

SOURCE = "X official recent-search sampled posts"
SEARCH_URL = "https://api.x.com/2/tweets/search/recent"
LOOKUP_URL = "https://api.x.com/2/tweets"
SOURCE_ID = "x-public-snapshot"
MAX_REPORT_BYTES = 6_000_000
MAX_TEXT = 25000
SCOPE_NOTICE = "仅代表配置关键词和观察账号的有限公开搜索样本，不是 X 全站或华语圈官方热榜。"
EVIDENCE_NOTICE = "原帖仅证明该作者公开发言；互动值仅为采样时的公开计数，不证明发言中的事实。"
SCORING_METHOD = "sample_interactions_velocity_freshness_v1"
DEFAULTS = {
    "enabled": False,
    "scope": "币圈、华人博主、互联网趣事",
    "keywords": ["币圈", "比特币", "Web3", "华语博主", "互联网趣事"],
    "watch_accounts": [],
    "max_results": 10,
    "lookback_hours": 18,
    "max_snapshot_age_hours": 3,
    "min_interactions": 20,
    "min_velocity_per_hour": 10,
    "minimum_sample_minutes": 10,
}
LEGACY_SETTING_FIELDS = set(DEFAULTS)
DEFAULTS.update(backend="official_api", agent_reach={
    "reader": "twitter_cli", "interval_minutes": 120, "failure_cooldown_minutes": 120,
    "timeout_seconds": 20, "max_requests": 6, "search_min_likes": 5,
})
DEFAULT_TRACKER = copy.deepcopy(DEFAULTS)
METRICS = {"likes": "like_count", "reposts": "retweet_count", "replies": "reply_count",
           "quotes": "quote_count", "views": "impression_count"}
INTERACTION_KEYS = ("likes", "reposts", "replies", "quotes")
TWEET_FIELDS = "created_at,author_id,lang,public_metrics,note_tweet,referenced_tweets,attachments"
MEDIA_FIELDS = "media_key,type,url,preview_image_url,alt_text,duration_ms,variants"
HANDLE = re.compile(r"[A-Za-z0-9_]{1,15}")
IDENTIFIER = re.compile(r"[1-9][0-9]{0,24}")
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
TRUNCATED = re.compile(r"(?:\u2026|\.{3})\s*(?:https://t\.co/[A-Za-z0-9]+)?\s*$")
REPORT_FIELDS = {
    "version", "status", "source", "scope", "scope_hash", "config_fingerprint", "query",
    "observed_at", "checked_at", "records", "sample_count", "returned_count", "max_results",
    "max_pages", "pages_read", "sample_is_exhaustive", "partial_sample", "filter_counts",
    "baseline_observed_at", "sample_author_count", "metric_basis", "scoring_method",
    "scope_notice", "evidence_notice", "requests_attempted", "requests_completed",
    "requested_resource_bounds", "resources_returned", "reason",
}
RECORD_FIELDS = {
    "id", "url", "text", "author_id", "author_name", "author_handle", "identity_source",
    "created_at", "observed_at", "lang", "metrics", "total_interactions", "velocity_per_hour",
    "growth", "observations", "score", "context_complete", "context_reason", "evidence_scope",
}
FILTER_REASONS = {
    "invalid_post", "invalid_date", "outside_window", "referenced_post", "protected_author",
    "non_chinese", "sensitive_content", "editorial_excluded", "duplicate_post", "refresh_missing",
}
FAILURE_REASONS = {"request_failed", "rate_limited", "access_denied", "invalid_response"}
STATUSES = {"sampled", "disabled", "missing_credentials", "failed", "concurrent_run_skipped",
            "duplicate_sample_skipped", "not_sampled", "invalid_snapshot", "expired"}


def validate_tracker(settings):
    """Validate a credential-free optional section and return independent defaults."""
    if settings is None:
        return copy.deepcopy(DEFAULTS)
    if not isinstance(settings, dict) or not set(settings) <= set(DEFAULTS) | {"discovery_mode"} or sensitive(settings):
        raise ValueError("Invalid X tracker settings")
    result = {**copy.deepcopy(DEFAULTS), **copy.deepcopy(settings)}
    if result.get("discovery_mode", "keywords") not in ("keywords", "broad"):
        raise ValueError("Unsupported X discovery mode")
    if result["backend"] not in ("official_api", "agent_reach"):
        raise ValueError("Unsupported X read backend")
    options = result["agent_reach"]
    if not isinstance(options, dict) or not set(options) <= set(DEFAULTS["agent_reach"]):
        raise ValueError("Invalid Agent Reach reader settings")
    options = {**DEFAULTS["agent_reach"], **options}
    if options["reader"] != "twitter_cli":
        raise ValueError("Unsupported Agent Reach reader")
    for field, low, high in (("interval_minutes", 60, 1440),
                             ("failure_cooldown_minutes", 60, 1440),
                             ("timeout_seconds", 5, 30), ("max_requests", 1, 6),
                             ("search_min_likes", 0, 1000)):
        if type(options[field]) is not int or not low <= options[field] <= high:
            raise ValueError("Invalid bounded X reader setting: " + field)
    result["agent_reach"] = copy.deepcopy(options)
    if type(result["enabled"]) is not bool:
        raise ValueError("X tracking enabled must be boolean")
    if not _text(result["scope"], 1, 200):
        raise ValueError("Invalid X tracking scope")
    keywords, accounts = result["keywords"], result["watch_accounts"]
    if (not isinstance(keywords, list) or len(keywords) > 20
            or any(not _text(k, 1, 40) or k != k.strip()
                   or re.search(r'["\\:()\r\n\t]', k) for k in keywords)
            or len(set(keywords)) != len(keywords)):
        raise ValueError("Use at most 20 short literal X keywords")
    if (not isinstance(accounts, list) or len(accounts) > 30
            or any(not isinstance(a, str) or not HANDLE.fullmatch(a) for a in accounts)
            or len({a.casefold() for a in accounts}) != len(accounts)):
        raise ValueError("Use distinct plain X usernames")
    if not keywords and not accounts:
        raise ValueError("X tracking requires keywords or watch accounts")
    for field, low, high, integer in (
        ("max_results", 10, 100, True), ("lookback_hours", 1, 168, False),
        ("max_snapshot_age_hours", 0.25, 24, False), ("min_interactions", 1, 1000000, True),
        ("min_velocity_per_hour", 1, 1000000, False), ("minimum_sample_minutes", 10, 1440, False),
    ):
        value = result[field]
        if (type(value) not in ((int,) if integer else (int, float))
                or not math.isfinite(value) or not low <= value <= high):
            raise ValueError("Invalid X tracker setting: " + field)
    if len(_query(result)) > 512:
        raise ValueError("X query exceeds 512 characters")
    return result


def _query(settings):
    terms = ['"' + word + '"' for word in settings["keywords"]]
    terms += ["from:" + account for account in settings["watch_accounts"]]
    if settings.get("discovery_mode") == "broad":
        return "(lang:zh-CN OR lang:zh-TW) -is:retweet -is:reply -is:quote"
    return ("(" + " OR ".join(terms) + ") (lang:zh-CN OR lang:zh-TW)"
            " -is:retweet -is:reply -is:quote")


def build_query(settings):
    return _query(validate_tracker(settings))


def _settings(cfg):
    if not isinstance(cfg, dict):
        raise ValueError("Invalid X tracker configuration")
    return validate_tracker(cfg.get("x_tracking"))


def _text(value, low, high):
    return (isinstance(value, str) and low <= len(value) <= high
            and bool(value.strip()) and not CONTROL.search(value) and not sensitive(value))


def _now(now):
    if getattr(now, "tzinfo", None) is None or now.utcoffset() is None:
        raise ValueError("X tracking time must include a timezone")
    return now.astimezone(UTC)


def _fingerprints(settings):
    scope = {"source": SOURCE, "query": _query(settings), "max_results": settings["max_results"],
             "lookback_hours": settings["lookback_hours"]}
    return (digest(json.dumps(scope, sort_keys=True, ensure_ascii=False)),
            digest(json.dumps({k: v for k, v in settings.items() if k in LEGACY_SETTING_FIELDS | {"discovery_mode"}},
                              sort_keys=True, ensure_ascii=False)))


def _empty(settings, now, status, reason=""):
    scope_hash, fingerprint = _fingerprints(settings)
    return {
        "version": 1, "status": status, "source": SOURCE, "scope": settings["scope"],
        "scope_hash": scope_hash, "config_fingerprint": fingerprint, "query": _query(settings),
        "observed_at": None, "checked_at": iso(now), "records": [], "sample_count": 0,
        "returned_count": 0, "max_results": settings["max_results"], "max_pages": 1,
        "pages_read": 0, "sample_is_exhaustive": False, "partial_sample": False,
        "filter_counts": {}, "baseline_observed_at": None, "sample_author_count": 0,
        "metric_basis": "public_metrics", "scoring_method": SCORING_METHOD,
        "scope_notice": SCOPE_NOTICE, "evidence_notice": EVIDENCE_NOTICE,
        "requests_attempted": 0, "requests_completed": 0,
        "requested_resource_bounds": {"posts": 0, "users": 0},
        "resources_returned": {"posts": 0, "users": 0}, "reason": reason,
    }


def _metrics(value):
    value = value if isinstance(value, dict) else {}
    return {name: n if type(n := value.get(raw)) is int and 0 <= n <= 10**15 else None
            for name, raw in METRICS.items()}


def _metric_values(value):
    if (not isinstance(value, dict) or set(value) != set(METRICS)
            or any(n is not None and (type(n) is not int or not 0 <= n <= 10**15)
                   for n in value.values())):
        raise ValueError("Invalid X metrics")
    return copy.deepcopy(value)


def _interactions(metrics):
    return (sum(metrics[k] for k in INTERACTION_KEYS)
            if all(metrics[k] is not None for k in INTERACTION_KEYS) else None)


def _growth(before, current, settings):
    if before is None:
        return None
    elapsed = (parse_date(current["observed_at"]) - parse_date(before["observed_at"])).total_seconds()
    a, b = before["metrics"], current["metrics"]
    if (not settings["minimum_sample_minutes"] * 60 <= elapsed <= 86400
            or any(a[k] is None or b[k] is None or b[k] < a[k] for k in METRICS)):
        return None
    deltas = {k: b[k] - a[k] for k in METRICS}
    delta = sum(deltas[k] for k in INTERACTION_KEYS)
    return {"from_observed_at": before["observed_at"], "to_observed_at": current["observed_at"],
            "interval_minutes": round(elapsed / 60, 6), "deltas": deltas,
            "interactions_delta": delta, "interactions_per_hour": round(delta * 3600 / elapsed, 6)}


def _score(metrics, growth, created, now, settings):
    # An explicitly heuristic sampling score, not a percentile or a platform rank.
    total = _interactions(metrics) or 0
    velocity = growth["interactions_per_hour"] if growth else 0
    age_hours = max(0, (now - created).total_seconds() / 3600)
    freshness = max(0, 1 - age_hours / settings["lookback_hours"])
    return round(100 * (0.65 * (1 - math.exp(-total / 100))
                        + 0.2 * (1 - math.exp(-velocity / 100)) + 0.15 * freshness), 2)


def _payload(value, maximum, credential=None):
    encoded = json.dumps(value, ensure_ascii=False)
    if (not isinstance(value, dict) or len(encoded.encode()) > 2_000_000
            or credential and len(credential) >= 8 and credential in encoded
            or value.get("errors") or "error" in value):
        raise ValueError("Invalid X response")
    data = value.get("data")
    if data is None and isinstance(value.get("meta"), dict) and value["meta"].get("result_count") == 0:
        data = []
    if not isinstance(data, list) or len(data) > maximum:
        raise ValueError("Invalid X posts response")
    includes = value.get("includes", {})
    if not isinstance(includes, dict):
        raise ValueError("Invalid X includes")
    users = includes.get("users", [])
    if not isinstance(users, list) or len(users) > maximum:
        raise ValueError("Invalid X users response")
    indexed = {}
    for user in users:
        if (not isinstance(user, dict) or not isinstance(user.get("id"), str)
                or not IDENTIFIER.fullmatch(user["id"]) or user["id"] in indexed):
            raise ValueError("Invalid X author expansion")
        indexed[user["id"]] = user
    # Optional media expansion never changes request count or text eligibility.
    # Only keys explicitly attached to this original may supply its files.
    assets = includes.get("media", [])
    media_by_key = {}
    if isinstance(assets, list):
        for asset in assets[:maximum * 4]:
            if isinstance(asset, dict) and isinstance(asset.get("media_key"), str):
                media_by_key[asset["media_key"]] = asset
    mapped = []
    for tweet in data:
        if isinstance(tweet, dict):
            tweet = dict(tweet)
            attachments = tweet.get("attachments")
            keys = attachments.get("media_keys") if isinstance(attachments, dict) else None
            if isinstance(keys, list):
                tweet["media"] = [media_by_key[key] for key in keys[:4]
                                  if isinstance(key, str) and key in media_by_key]
        mapped.append(tweet)
    meta = value.get("meta", {})
    if not isinstance(meta, dict):
        raise ValueError("Invalid X meta")
    return mapped, indexed, bool(meta.get("next_token"))


def _record(tweet, users, cfg, settings, now, prior=None, *, lookup=False):
    if (not isinstance(tweet, dict) or not isinstance(tweet.get("id"), str)
            or not IDENTIFIER.fullmatch(tweet["id"]) or not isinstance(tweet.get("author_id"), str)
            or not IDENTIFIER.fullmatch(tweet["author_id"])):
        return None, "invalid_post"
    created = parse_date(tweet.get("created_at"))
    if not created:
        return None, "invalid_date"
    if not now - timedelta(hours=settings["lookback_hours"]) <= created <= now:
        return None, "outside_window"
    for field in ("referenced_tweets", "referenced_posts"):
        if field in tweet and not isinstance(tweet[field], list):
            return None, "invalid_post"
    if (tweet.get("referenced_tweets") or tweet.get("referenced_posts")
            or tweet.get("in_reply_to_user_id") or tweet.get("is_quote_status") is True):
        return None, "referenced_post"
    author = users.get(tweet["author_id"], {})
    if "protected" in author and type(author["protected"]) is not bool:
        return None, "invalid_post"
    if author.get("protected") is True:
        return None, "protected_author"
    lang = tweet.get("lang")
    if lang not in ("zh", "zh-cn", "zh-tw", "zh-CN", "zh-TW"):
        return None, "non_chinese"
    text = tweet.get("text")
    if not _text(text, 1, MAX_TEXT):
        return None, "sensitive_content" if sensitive(text) else "invalid_post"
    complete, context_reason = True, "complete_original"
    if "note_tweet" in tweet or "note_post" in tweet:
        note = tweet.get("note_tweet", tweet.get("note_post"))
        if (not isinstance(note, dict) or not _text(note.get("text"), 1, MAX_TEXT)
                or note.get("truncated") is True or note.get("is_truncated") is True):
            complete, context_reason = False, "needs_full_text"
        else:
            text = note["text"]
    elif TRUNCATED.search(text) or tweet.get("truncated") is True:
        complete, context_reason = False, "needs_full_text"
    if sensitive(text):
        return None, "sensitive_content"
    if news_blocked({"title": "", "summary": text}, cfg):
        return None, "editorial_excluded"
    handle = author.get("username")
    handle = handle if isinstance(handle, str) and HANDLE.fullmatch(handle) else None
    name = author.get("name")
    name = name if _text(name, 1, 100) else None
    identity = "api_expansion" if handle else "author_id_only"
    # A prior handle is display metadata only. Lookup URL always uses immutable ID;
    # the previous text/date/metrics are never substituted for the fresh response.
    if lookup and prior and prior["author_id"] == tweet["author_id"]:
        if handle is None:
            handle, name = prior["author_handle"], prior["author_name"]
            identity = "previous_sample_metadata" if handle else "author_id_only"
    url = ("https://x.com/" + handle + "/status/" + tweet["id"]
           if handle and not lookup else "https://x.com/i/web/status/" + tweet["id"])
    metrics = _metrics(tweet.get("public_metrics"))
    current = {"observed_at": iso(now), "metrics": metrics}
    before = (prior["observations"][-1] if prior
              and prior["author_id"] == tweet["author_id"] and prior["created_at"] == iso(created) else None)
    growth = _growth(before, current, settings)
    record = {
        "id": tweet["id"], "url": url, "text": text, "author_id": tweet["author_id"],
        "author_name": name, "author_handle": handle, "identity_source": identity,
        "created_at": iso(created), "observed_at": iso(now), "lang": lang, "metrics": metrics,
        "total_interactions": _interactions(metrics),
        "velocity_per_hour": growth["interactions_per_hour"] if growth else None,
        "growth": growth, "observations": ([copy.deepcopy(before)] if before and growth else []) + [current],
        "score": _score(metrics, growth, created, now, settings), "context_complete": complete,
        "context_reason": context_reason, "evidence_scope": EVIDENCE_NOTICE,
    }
    media = extract_x_media(tweet, url)
    if media:
        record["media"] = media
    return record, None


def _failure_reason(error):
    if isinstance(error, RemoteError):
        if error.status == 429:
            return "rate_limited"
        if error.status in (401, 403):
            return "access_denied"
        return "request_failed"
    return "invalid_response" if isinstance(error, (ValueError, TypeError, KeyError, OverflowError)) else "request_failed"


def _check_key(key):
    if key is not None and (not isinstance(key, str) or len(key) > 8192
                            or re.search(r"[\s\x00-\x1f\x7f]", key)):
        raise ValueError("Invalid X read credential")


def collect_sample(cfg, http, key, now, previous=None):
    """At most one search and one bounded lookup, with no paid retry or link fetch."""
    now, settings = _now(now), _settings(cfg)
    if not settings["enabled"]:
        return _empty(settings, now, "disabled")
    _check_key(key)
    if not key:
        return _empty(settings, now, "missing_credentials")
    report = _empty(settings, now, "sampled")
    before = _validate_report(previous, cfg, now) if previous is not None else None
    before = before if before and before["status"] == "sampled" else None
    if before and not now - timedelta(hours=24) <= parse_date(before["observed_at"]) < now:
        before = None
    old = {row["id"]: row for row in before["records"]} if before else {}
    refresh = [row["id"] for row in before["records"]
               if parse_date(row["created_at"]) >= now - timedelta(hours=settings["lookback_hours"])] if before else []
    refresh = refresh[:settings["max_results"]]
    report["requested_resource_bounds"] = {"posts": settings["max_results"] + len(refresh),
                                            "users": settings["max_results"]}
    headers = {"Authorization": "Bearer " + key}
    params = {"query": _query(settings), "max_results": settings["max_results"],
              "start_time": iso(now - timedelta(hours=settings["lookback_hours"])).replace("+00:00", "Z"),
              "tweet.fields": TWEET_FIELDS, "expansions": "author_id,attachments.media_keys",
              "user.fields": "username,name,protected", "media.fields": MEDIA_FIELDS}
    counts, result = Counter(), {}
    try:
        report["requests_attempted"] += 1
        raw, _ = http.json(SEARCH_URL + "?" + urlencode(params), headers=headers, safe_read=True, attempts=1)
        data, users, partial = _payload(raw, settings["max_results"], key)
        report["requests_completed"] += 1
        report["pages_read"], report["partial_sample"] = 1, partial
        report["resources_returned"] = {"posts": len(data), "users": len(users)}
        for tweet in data:
            row, reason = _record(tweet, users, cfg, settings, now,
                                  old.get(tweet.get("id")) if isinstance(tweet, dict) else None)
            if reason:
                counts[reason] += 1
            elif row["id"] in result:
                counts["duplicate_post"] += 1
            else:
                result[row["id"]] = row
        # Refresh only unseen prior IDs. This avoids duplicate downloads within the
        # same run while retaining monitored originals that fell out of latest search.
        refresh = [post_id for post_id in refresh if post_id not in result]
        if refresh:
            report["requested_resource_bounds"]["posts"] = settings["max_results"] + len(refresh)
            lookup_params = {"ids": ",".join(refresh), "tweet.fields": TWEET_FIELDS,
                             "expansions": "attachments.media_keys", "media.fields": MEDIA_FIELDS}
            report["requests_attempted"] += 1
            raw, _ = http.json(LOOKUP_URL + "?" + urlencode(lookup_params), headers=headers, safe_read=True, attempts=1)
            refreshed, lookup_users, _ = _payload(raw, len(refresh), key)
            report["requests_completed"] += 1
            report["resources_returned"]["posts"] += len(refreshed)
            report["resources_returned"]["users"] += len(lookup_users)
            seen_refresh = set()
            for tweet in refreshed:
                post_id = tweet.get("id") if isinstance(tweet, dict) else None
                prior = old.get(post_id)
                fresh_created = parse_date(tweet.get("created_at")) if isinstance(tweet, dict) else None
                if (post_id not in refresh or not prior or tweet.get("author_id") != prior["author_id"]
                        or not fresh_created or iso(fresh_created) != prior["created_at"]):
                    raise ValueError("X lookup identity mismatch")
                seen_refresh.add(post_id)
                row, reason = _record(tweet, lookup_users, cfg, settings, now, prior, lookup=True)
                if reason:
                    counts[reason] += 1
                elif row["id"] in result:
                    counts["duplicate_post"] += 1
                else:
                    result[row["id"]] = row
            counts["refresh_missing"] += len(set(refresh) - seen_refresh)
        else:
            report["requested_resource_bounds"]["posts"] = settings["max_results"]
    except Exception as error:
        # Exception strings and untrusted response bodies never reach a report.
        report.update(status="failed", records=[], returned_count=report["resources_returned"]["posts"],
                      reason=_failure_reason(error))
        return report
    records = sorted(result.values(), key=lambda row: (-row["score"], row["created_at"], row["id"]))
    report.update(observed_at=iso(now), records=records, sample_count=len(records),
                  returned_count=report["resources_returned"]["posts"],
                  filter_counts={k: v for k, v in sorted(counts.items()) if v},
                  baseline_observed_at=before["observed_at"] if before else None,
                  sample_author_count=len({row["author_id"] for row in records}))
    return report


def _validate_record(row, report, cfg, settings, now):
    if (not isinstance(row, dict) or set(row) - {"media"} != RECORD_FIELDS or sensitive(row)
            or not isinstance(row["id"], str) or not IDENTIFIER.fullmatch(row["id"])
            or not isinstance(row["author_id"], str) or not IDENTIFIER.fullmatch(row["author_id"])
            or not _text(row["text"], 1, MAX_TEXT)):
        raise ValueError("Invalid X snapshot record")
    handle, name = row["author_handle"], row["author_name"]
    if (handle is not None and (not isinstance(handle, str) or not HANDLE.fullmatch(handle))
            or name is not None and not _text(name, 1, 100)):
        raise ValueError("Invalid X author metadata")
    identity = row["identity_source"]
    if identity not in ("api_expansion", "author_id_only", "previous_sample_metadata"):
        raise ValueError("Invalid X identity metadata")
    expected_url = ("https://x.com/" + handle + "/status/" + row["id"]
                    if identity == "api_expansion" and handle else "https://x.com/i/web/status/" + row["id"])
    if row["url"] != expected_url:
        raise ValueError("Invalid original X URL")
    created, observed = parse_date(row["created_at"]), parse_date(row["observed_at"])
    if (not created or not observed or iso(created) != row["created_at"]
            or row["observed_at"] != report["observed_at"]
            or not observed - timedelta(hours=settings["lookback_hours"]) <= created <= observed <= now
            or row["lang"] not in ("zh", "zh-cn", "zh-tw", "zh-CN", "zh-TW")
            or news_blocked({"title": "", "summary": row["text"]}, cfg)):
        raise ValueError("Invalid X snapshot time or text")
    if (type(row["context_complete"]) is not bool
            or row["context_reason"] != ("complete_original" if row["context_complete"] else "needs_full_text")
            or row["evidence_scope"] != EVIDENCE_NOTICE):
        raise ValueError("Invalid X evidence scope")
    metrics = _metric_values(row["metrics"])
    observations = row["observations"]
    if not isinstance(observations, list) or not 1 <= len(observations) <= 2:
        raise ValueError("Invalid X observations")
    checked = []
    for observation in observations:
        if (not isinstance(observation, dict) or set(observation) != {"observed_at", "metrics"}
                or not (date := parse_date(observation["observed_at"]))
                or iso(date) != observation["observed_at"] or not created <= date <= observed):
            raise ValueError("Invalid X observation")
        checked.append({"observed_at": observation["observed_at"], "metrics": _metric_values(observation["metrics"])})
    if checked[-1] != {"observed_at": row["observed_at"], "metrics": metrics}:
        raise ValueError("X latest metrics differ")
    growth = _growth(checked[0], checked[-1], settings) if len(checked) == 2 else None
    if (len(checked) == 2 and growth is None
            or json.dumps(row["growth"], sort_keys=True, allow_nan=False) != json.dumps(growth, sort_keys=True)
            or row["total_interactions"] != _interactions(metrics)
            or row["total_interactions"] is not None and type(row["total_interactions"]) is not int
            or row["velocity_per_hour"] != (growth["interactions_per_hour"] if growth else None)
            or row["velocity_per_hour"] is not None and type(row["velocity_per_hour"]) not in (int, float)
            or type(row["score"]) not in (int, float)
            or row["score"] != _score(metrics, growth, created, observed, settings)):
        raise ValueError("Invalid X derived sampling values")
    return copy.deepcopy(row)


def _validate_report(report, cfg, now):
    """Accept only exact adapter output matching the configured source fingerprint."""
    try:
        now, settings = _now(now), _settings(cfg)
        report = sanitize_report_media(report)
        if (not isinstance(report, dict) or set(report) != REPORT_FIELDS or sensitive(report)
                or len(json.dumps(report, ensure_ascii=False, allow_nan=False).encode()) > MAX_REPORT_BYTES):
            return None
        scope_hash, fingerprint = _fingerprints(settings)
        if (type(report["version"]) is not int or report["version"] != 1 or report["source"] != SOURCE
                or report["scope_hash"] != scope_hash or report["config_fingerprint"] != fingerprint
                or report["scope"] != settings["scope"] or report["query"] != _query(settings)
                or report["status"] not in STATUSES or type(report["max_results"]) is not int
                or report["max_results"] != settings["max_results"]
                or type(report["max_pages"]) is not int or report["max_pages"] != 1
                or report["sample_is_exhaustive"] is not False
                or type(report["partial_sample"]) is not bool
                or report["metric_basis"] != "public_metrics" or report["scoring_method"] != SCORING_METHOD
                or report["scope_notice"] != SCOPE_NOTICE or report["evidence_notice"] != EVIDENCE_NOTICE
                or not (checked := parse_date(report["checked_at"])) or iso(checked) != report["checked_at"]
                or checked > now):
            return None
        observed = parse_date(report["observed_at"])
        if report["status"] == "sampled":
            if not observed or iso(observed) != report["observed_at"] or observed != checked:
                return None
        elif report["observed_at"] is not None or report["records"]:
            return None
        for field, maximum in (("sample_count", 2 * settings["max_results"]),
                               ("returned_count", 2 * settings["max_results"]),
                               ("sample_author_count", 2 * settings["max_results"]),
                               ("pages_read", 1), ("requests_attempted", 2), ("requests_completed", 2)):
            if type(report[field]) is not int or not 0 <= report[field] <= maximum:
                return None
        if report["requests_completed"] > report["requests_attempted"]:
            return None
        if (report["status"] == "sampled" and (report["requests_completed"] < 1
                                                or report["requests_completed"] != report["requests_attempted"]
                                                or report["pages_read"] != 1)):
            return None
        if (not isinstance(report["records"], list) or len(report["records"]) != report["sample_count"]
                or len(report["records"]) > 2 * settings["max_results"]
                or not isinstance(report["filter_counts"], dict)
                or not set(report["filter_counts"]) <= FILTER_REASONS
                or any(type(n) is not int or not 0 <= n <= 2 * settings["max_results"]
                       for n in report["filter_counts"].values())):
            return None
        for field in ("requested_resource_bounds", "resources_returned"):
            values = report[field]
            if (not isinstance(values, dict) or set(values) != {"posts", "users"}
                    or any(type(n) is not int or not 0 <= n <= 2 * settings["max_results"] for n in values.values())):
                return None
        if report["resources_returned"]["posts"] != report["returned_count"]:
            return None
        if (report["sample_count"] > report["returned_count"]
                or any(report["resources_returned"][kind] > report["requested_resource_bounds"][kind]
                       for kind in ("posts", "users"))
                or report["requested_resource_bounds"]["users"] > settings["max_results"]):
            return None
        if report["status"] == "failed":
            if report["reason"] not in FAILURE_REASONS:
                return None
        elif report["reason"]:
            return None
        baseline = report["baseline_observed_at"]
        if baseline is not None and (not observed or not (bdate := parse_date(baseline))
                                     or iso(bdate) != baseline or bdate >= observed):
            return None
        records = [_validate_record(row, report, cfg, settings, now) for row in report["records"]]
        if (len({row["id"] for row in records}) != len(records)
                or len({row["author_id"] for row in records}) != report["sample_author_count"]
                or records != sorted(records, key=lambda row: (-row["score"], row["created_at"], row["id"]))):
            return None
        return copy.deepcopy(report)
    except (ValueError, TypeError, KeyError, OverflowError, AttributeError):
        return None


def load_snapshot(db, cfg, now):
    """Read durable successful snapshots, never a runner's temporary filesystem."""
    if _settings(cfg)["backend"] == "agent_reach":
        from .x_cli_tracking import load_cli_snapshot
        return load_cli_snapshot(db, cfg, now)
    now, settings = _now(now), _settings(cfg)
    if not settings["enabled"]:
        return None
    cutoff = iso(now - timedelta(hours=settings["max_snapshot_age_hours"]))
    rows = db.rows("SELECT stats_json,started_at,finished_at FROM runs WHERE status=? AND bucket LIKE ? "
                   "AND started_at>=? AND finished_at<=? ORDER BY finished_at DESC LIMIT 24",
                   ("x_trends_complete", "x-tracker:%", cutoff, iso(now)))
    for row in rows:
        raw = row.get("stats_json")
        if not isinstance(raw, str) or len(raw.encode()) > MAX_REPORT_BYTES + 32:
            continue
        try:
            stats = json.loads(raw)
            if not isinstance(stats, dict) or set(stats) != {"x_trends"}:
                continue
            report = _validate_report(stats["x_trends"], cfg, now)
            if (report and report["status"] == "sampled" and report["observed_at"] >= cutoff
                    and row.get("started_at") == report["observed_at"]
                    and row.get("finished_at") == report["observed_at"]):
                return report
        except (ValueError, TypeError, OverflowError):
            continue
    return None


def run_tracking(cfg, db, http, key, now, run_id=None):
    """Serialize and persist the sample using existing runs; no DDL or publishing."""
    now, settings = _now(now), _settings(cfg)
    if not settings["enabled"]:
        return _empty(settings, now, "disabled")
    _check_key(key)
    if not key:
        return _empty(settings, now, "missing_credentials")
    with db.lock() as acquired:
        if not acquired:
            return _empty(settings, now, "concurrent_run_skipped")
        scope_hash, _ = _fingerprints(settings)
        bucket = "x-tracker:" + str(int(now.timestamp()) // 7200) + ":" + scope_hash[:16]
        run_id = run_id or str(uuid.uuid4())
        if not db.start_run(run_id, bucket, now):
            return _empty(settings, now, "duplicate_sample_skipped")
        previous = load_snapshot(db, cfg, now)
        report = collect_sample(cfg, http, key, now, previous)
        db.finish_run(run_id, "x_trends_complete" if report["status"] == "sampled" else "x_trends_failed",
                      now, {"x_trends": report}, None if report["status"] == "sampled" else report["reason"])
        return report


def report_to_news(report, cfg, now):
    """Keep SQL news fields fixed; return separate complete sampling context."""
    if _settings(cfg)["backend"] == "agent_reach":
        from .x_cli_tracking import cli_report_to_news
        return cli_report_to_news(report, cfg, now)
    now, settings = _now(now), _settings(cfg)
    if not settings["enabled"]:
        return [], {}
    checked = _validate_report(report, cfg, now)
    if (not checked or checked["status"] != "sampled"
            or parse_date(checked["observed_at"]) < now - timedelta(hours=settings["max_snapshot_age_hours"])):
        return [], {}
    news, context = [], {}
    max_age = min(settings["lookback_hours"], cfg.get("collection", {}).get("max_age_hours", 18))
    for row in checked["records"]:
        total, velocity = row["total_interactions"], row["velocity_per_hour"]
        if (not row["context_complete"] or len(row["text"].strip()) < 40
                or parse_date(row["created_at"]) < now - timedelta(hours=max_age)
                or not (total is not None and total >= settings["min_interactions"]
                        or velocity is not None and velocity >= settings["min_velocity_per_hour"])):
            continue
        author = row["author_handle"] or row["author_id"]
        title = "X 公开作者 " + author + "：" + row["text"].splitlines()[0][:240]
        summary = "作者公开原帖，仅证明作者发言，不是独立事实核验。\n" + row["text"]
        # Usernames and expansion availability can change. An immutable ID URL
        # keeps production URL identity stable across search and lookup samples.
        stable_url = "https://x.com/i/web/status/" + row["id"]
        item = asdict(News(digest(stable_url), SOURCE_ID, stable_url, title, summary,
                           row["created_at"], 0.9, 1, "X公开作者:" + row["author_id"], digest(normalize(title)),
                           normalize_media(row.get("media"), stable_url)))
        news.append(item)
        context[item["id"]] = {"full_text": row["text"], "original_url": row["url"],
                               "author_id": row["author_id"], "author_handle": row["author_handle"],
                               "author_name": row["author_name"], "created_at": row["created_at"],
                               "observed_at": row["observed_at"], "metrics": copy.deepcopy(row["metrics"]),
                               "observations": copy.deepcopy(row["observations"]), "growth": copy.deepcopy(row["growth"]),
                               "score": row["score"], "scope": checked["scope"], "scope_hash": checked["scope_hash"],
                               "scope_notice": SCOPE_NOTICE, "evidence_scope": EVIDENCE_NOTICE}
        if item["media"]:
            context[item["id"]]["media"] = copy.deepcopy(item["media"])
    return news, context


def public_report(report, cfg, now):
    """Whitelist public display fields; invalid, missing or expired data stays empty."""
    if _settings(cfg)["backend"] == "agent_reach" or isinstance(report, dict) and report.get("version") == 2:
        from .x_cli_tracking import public_cli_report
        return public_cli_report(report, cfg, now)
    now, settings = _now(now), _settings(cfg)
    if not settings["enabled"]:
        checked = _empty(settings, now, "disabled")
    elif report is None:
        checked = _empty(settings, now, "not_sampled")
    else:
        checked = _validate_report(report, cfg, now) or _empty(settings, now, "invalid_snapshot")
    if (checked["status"] == "sampled"
            and parse_date(checked["observed_at"]) < now - timedelta(hours=settings["max_snapshot_age_hours"])):
        checked = {**checked, "status": "expired", "records": [], "sample_count": 0, "sample_author_count": 0}
    fields = ("version", "status", "source", "scope", "observed_at", "checked_at", "records", "sample_count",
              "returned_count", "max_results", "max_pages", "pages_read", "sample_is_exhaustive", "partial_sample",
              "filter_counts", "baseline_observed_at", "sample_author_count", "metric_basis", "scoring_method",
              "scope_notice", "evidence_notice", "requests_attempted", "requests_completed",
              "requested_resource_bounds", "resources_returned", "reason")
    result = {field: copy.deepcopy(checked[field]) for field in fields}
    result["public_posts_created"] = 0
    result["ai_calls"] = 0
    result["publication_calls"] = 0
    return result
