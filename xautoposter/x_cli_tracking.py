"""Durable, bounded Agent Reach X snapshots; no AI or publisher imports.

The reader is injected and exposes only doctor/search/user_posts/lookup. All
reader output is untrusted. Original statement identity never verifies factual
claims. V2 snapshots carry a nonrecursive real baseline so derived values can be
recomputed instead of trusting saved scores or fabricated growth.
"""

import copy
import json
import math
import re
import unicodedata
import uuid
from collections import Counter
from dataclasses import asdict
from datetime import UTC, timedelta
from urllib.parse import urlsplit

from .collectors import News
from .editorial import news_blocked
from .media import extract_x_media, normalize_media, sanitize_report_media
from .security import sensitive
from .util import digest, iso, normalize, now_utc, parse_date
from .x_hotspots import INTERACTION_KEYS, METRIC_KEYS, build_hotspots, copied_statement, is_low_information_promotion

SOURCE_ID = "x-public-snapshot"
SOURCE = "Agent Reach / restricted X public-post reader"
MAX_REPORT_BYTES = 6_000_000
MAX_OPERATION_RESULTS = 20
MAX_RECORDS = 120
SCORING_METHOD = "bounded_event_candidate_priority_v2"
SCOPE_NOTICE = "仅代表配置关键词和观察账号的有限公开样本，不是 X 全站或华语圈官方热榜。"
EVIDENCE_NOTICE = "原帖仅证明该作者公开发言；公开互动计数不证明发言中的事实。"
HANDLE = re.compile(r"[A-Za-z0-9_]{1,15}")
POST_ID = re.compile(r"[1-9][0-9]{0,24}")
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
TRUNCATED = re.compile(r"(?:\u2026|\.{3})\s*(?:https://t\.co/[A-Za-z0-9]+)?\s*$")
CLI_REPORT_FIELDS = {
    "version", "backend", "reader", "status", "reason", "source", "scope", "scope_hash",
    "config_fingerprint", "query", "observed_at", "checked_at", "manual_preview", "records",
    "topics", "baseline", "discussed_topic_ids", "sample_count", "sample_author_count",
    "returned_count", "max_results", "max_requests", "requests_attempted", "requests_completed",
    "partial_sample", "sample_is_exhaustive", "filter_counts", "scoring_method", "metric_basis",
    "scope_notice", "evidence_notice", "connection", "discoveries", "ai_calls", "publication_calls",
}
CLI_RECORD_FIELDS = {
    "id", "url", "text", "author_id", "author_handle", "author_name", "identity_source",
    "created_at", "observed_at", "lang", "metrics", "context_complete", "context_reason",
    "evidence_scope", "observations", "growth", "total_interactions", "velocity_per_hour", "score",
}
BASELINE_RECORD_FIELDS = CLI_RECORD_FIELDS - {"score"}
CLI_STATUSES = {
    "sampled", "discovery_only", "failed", "disabled", "missing_credentials",
    "connection_unavailable", "cooldown_active", "concurrent_run_skipped",
    "duplicate_sample_skipped", "not_sampled", "invalid_snapshot", "expired",
}
CLI_REASON_CODES = {
    "", "explicit_credentials_required", "invalid_explicit_credentials", "backend_not_installed",
    "unsupported_backend_version", "backend_contract_changed", "authentication_failed",
    "read_endpoint_unavailable", "network_error", "rate_limited", "timeout", "invalid_response",
    "output_limit", "unsafe_operation", "resource_limit", "index_discovery_only",
    "index_backend_unavailable", "recent_failure_cooldown",
}
FILTER_REASONS = {
    "invalid_post", "invalid_date", "outside_window", "sensitive_content", "editorial_excluded",
    "advertising", "referenced_post", "duplicate_post", "refresh_missing", "incomplete_context",
    "restricted_visibility", "protected_author", "missing_author_identity", "missing_original_text", "promoted_post",
    "non_chinese", "outside_scope",
}
RAW_RECORD_REQUIRED = {"id", "url", "text", "author_id", "author_handle", "author_name",
                       "created_at", "observed_at", "lang", "metrics", "context_complete"}
CONNECTION_FIELDS = {"backend", "status", "reason", "checked_at", "installed", "version",
                     "supported_version", "available", "credential_present", "online_verified",
                     "browser_credentials_accessed"}
CONNECTION_STATUSES = {"ready_unverified", "ok", "missing_credentials", "unavailable", "rate_limited",
                       "timeout", "invalid_response", "policy_blocked", "not_checked"}
DISCOVERY_FIELDS = {"url", "title", "discovered_at", "source", "evidence_scope"}


def _now(now):
    if getattr(now, "tzinfo", None) is None or now.utcoffset() is None:
        raise ValueError("X sampling time must include a timezone")
    return now.astimezone(UTC)


def _settings(cfg):
    # Lazy import preserves the legacy tracker/config dependency direction.
    from .x_trends import validate_tracker
    if not isinstance(cfg, dict):
        raise ValueError("Invalid X tracking configuration")
    return validate_tracker(cfg.get("x_tracking"))


def _query(settings):
    words = ['"' + word + '"' for word in settings["keywords"]]
    minimum = settings["agent_reach"]["search_min_likes"]
    interest = " min_faves:" + str(minimum) if minimum else ""
    if settings.get("discovery_mode") == "broad":
        return "lang:zh -filter:retweets -filter:replies" + interest
    return ("(" + " OR ".join(words) + ") lang:zh -filter:retweets -filter:replies" + interest
            if words else "")


def _search_queries(settings, now=None):
    # A broad OR search is easily dominated by one noisy keyword (e.g. AI).
    # Keep every query bounded, retaining the existing total request ceiling.
    words = settings["keywords"]
    if settings.get("discovery_mode") == "broad":
        # One keyword-free discovery plus two rotating topic samples. Reserve
        # capacity for a real re-observation and the watched account (2 reads).
        groups = [words[i:i + 6] for i in range(0, len(words), 6)]
        turn = int(now.timestamp()) // (settings["agent_reach"]["interval_minutes"] * 60) if now else 0
        chosen = [groups[(turn * 2 + i) % len(groups)] for i in range(min(2, len(groups)))]
        return [_query(settings)] + [_query({**settings, "discovery_mode": "keywords", "keywords": group}) for group in chosen]
    return [_query({**settings, "keywords": words[i:i + 6]})
            for i in range(0, len(words), 6)]


def _scope_matches(text, handle, settings):
    """Search results are untrusted; URL fragments must not match short keywords."""
    if handle and handle.casefold() in {h.casefold() for h in settings["watch_accounts"]}:
        return True
    body = unicodedata.normalize("NFKC", re.sub(r"https?://\S+", "", text)).casefold()
    if settings.get("discovery_mode") == "broad" and re.search(r"[\u3400-\u9fff]", body):
        return True
    for word in settings["keywords"]:
        word = unicodedata.normalize("NFKC", word).casefold()
        if word.isascii() and word.replace(" ", "").isalnum():
            if re.search(r"(?<![a-z0-9_])" + re.escape(word) + r"(?![a-z0-9_])", body):
                return True
        elif word in body:
            return True
    return False


def _fingerprints(settings):
    scope = {key: settings[key] for key in ("backend", "scope", "keywords", "watch_accounts",
                                            "max_results", "lookback_hours")}
    if "discovery_mode" in settings:
        scope["discovery_mode"] = settings["discovery_mode"]
    scope["reader"] = settings["agent_reach"]["reader"]
    return (digest(json.dumps(scope, sort_keys=True, ensure_ascii=False)),
            digest(json.dumps(settings, sort_keys=True, ensure_ascii=False)))


def _connection(now, raw=None):
    raw = raw if isinstance(raw, dict) else {}
    status = raw.get("status") if raw.get("status") in CONNECTION_STATUSES else "not_checked"
    if raw.get("available") is True:
        status = "ready_unverified" if raw.get("online_verified") is not True else "ok"
    result = {"backend": "agent_reach", "status": status,
              "reason": raw.get("reason", "") if raw.get("reason", "") in CLI_REASON_CODES else "invalid_response",
              "checked_at": iso(now), "installed": raw.get("installed") is True,
              "version": None, "supported_version": None,
              "available": raw.get("available") is True,
              "credential_present": raw.get("credential_present", raw.get("explicit_credentials_present")) is True,
              "online_verified": raw.get("online_verified") is True,
              "browser_credentials_accessed": False}
    for field in ("version", "supported_version"):
        value = raw.get(field)
        if isinstance(value, str) and re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,3}", value):
            result[field] = value
    return result


def _empty(settings, now, status, reason="", manual_preview=False, connection=None):
    scope_hash, fingerprint = _fingerprints(settings)
    return {
        "version": 2, "backend": "agent_reach", "reader": settings["agent_reach"]["reader"],
        "status": status, "reason": reason, "source": SOURCE, "scope": settings["scope"],
        "scope_hash": scope_hash, "config_fingerprint": fingerprint, "query": _query(settings),
        "observed_at": None, "checked_at": iso(now), "manual_preview": manual_preview,
        "records": [], "topics": [], "baseline": None, "discussed_topic_ids": [],
        "sample_count": 0, "sample_author_count": 0, "returned_count": 0,
        "max_results": min(settings["max_results"], MAX_OPERATION_RESULTS),
        "max_requests": settings["agent_reach"]["max_requests"],
        "requests_attempted": 0, "requests_completed": 0, "partial_sample": False,
        "sample_is_exhaustive": False, "filter_counts": {}, "scoring_method": SCORING_METHOD,
        "metric_basis": "observed_public_counters_or_null", "scope_notice": SCOPE_NOTICE,
        "evidence_notice": EVIDENCE_NOTICE, "connection": connection or _connection(now),
        "discoveries": [], "ai_calls": 0, "publication_calls": 0,
    }


def _metrics(raw):
    if (not isinstance(raw, dict) or set(raw) != set(METRIC_KEYS)
            or any(n is not None and (type(n) is not int or not 0 <= n <= 10**15) for n in raw.values())):
        raise ValueError("Invalid X public counters")
    return copy.deepcopy(raw)


def _growth(observations, settings):
    if len(observations) != 2:
        return None
    before, current = observations
    elapsed = (parse_date(current["observed_at"]) - parse_date(before["observed_at"])).total_seconds()
    a, b = before["metrics"], current["metrics"]
    if (not settings["minimum_sample_minutes"] * 60 <= elapsed <= 86400
            or any(a[key] is None or b[key] is None or b[key] < a[key] for key in INTERACTION_KEYS)):
        return None
    delta = {key: b[key] - a[key] if a[key] is not None and b[key] is not None and b[key] >= a[key]
             else None for key in METRIC_KEYS}
    interactions = sum(delta[key] for key in INTERACTION_KEYS)
    return {"from_observed_at": before["observed_at"], "to_observed_at": current["observed_at"],
            "interval_minutes": round(elapsed / 60, 6), "deltas": delta,
            "interactions_delta": interactions, "interactions_per_hour": round(interactions * 3600 / elapsed, 6)}


def _record(raw, cfg, settings, now, prior=None):
    if isinstance(raw, dict):
        # Bad optional attachments must not discard a complete original text.
        media = extract_x_media(raw, raw.get("url"))
        raw = {key: value for key, value in raw.items() if key != "media"}
        if media:
            raw["media"] = media
    if not isinstance(raw, dict) or sensitive(raw):
        return None, "sensitive_content" if sensitive(raw) else "invalid_post"
    post_id, text = raw.get("id"), raw.get("text")
    if (not isinstance(post_id, str) or not POST_ID.fullmatch(post_id)
            or not isinstance(text, str) or not 1 <= len(text) <= 25000 or CONTROL.search(text)):
        return None, "invalid_post"
    created, observed = parse_date(raw.get("created_at")), parse_date(raw.get("observed_at"))
    if not created or not observed:
        return None, "invalid_date"
    if not now - timedelta(hours=settings["lookback_hours"]) <= created <= observed <= now:
        return None, "outside_window"
    author, handle, name = raw.get("author_id"), raw.get("author_handle"), raw.get("author_name")
    if (author is not None and (not isinstance(author, str) or not POST_ID.fullmatch(author))
            or handle is not None and (not isinstance(handle, str) or not HANDLE.fullmatch(handle))
            or author is None and handle is None
            or name is not None and (not isinstance(name, str) or not 1 <= len(name) <= 200 or CONTROL.search(name))):
        return None, "invalid_post"
    try:
        link = urlsplit(raw.get("url", ""))
        expected = r"/(?:[A-Za-z0-9_]{1,15}|i/web)/status/" + re.escape(post_id) + r"/?"
        if (link.scheme != "https" or link.hostname not in {"x.com", "www.x.com"}
                or link.username or link.password or link.port not in (None, 443)
                or link.query or link.fragment or not re.fullmatch(expected, link.path)):
            return None, "invalid_post"
        path_handle = link.path.strip("/").split("/")[0]
        if not link.path.startswith("/i/web/status/") and (handle is None or path_handle.casefold() != handle.casefold()):
            return None, "invalid_post"
        metrics = _metrics(raw.get("metrics"))
    except (ValueError, TypeError):
        return None, "invalid_post"
    for field in ("is_reply", "is_quote", "is_repost"):
        if field in raw and type(raw[field]) is not bool:
            return None, "invalid_post"
        if raw.get(field) is True:
            return None, "referenced_post"
    if raw.get("referenced_tweets") or raw.get("referenced_posts"):
        return None, "referenced_post"
    if news_blocked({"title": "", "summary": text}, cfg):
        return None, "editorial_excluded"
    if is_low_information_promotion(text):
        return None, "advertising"
    complete = raw.get("context_complete")
    if type(complete) is not bool:
        return None, "invalid_post"
    complete = complete and not TRUNCATED.search(text) and raw.get("truncated") is not True
    lang = raw.get("lang")
    if lang is not None and (not isinstance(lang, str) or not re.fullmatch(r"[A-Za-z-]{2,20}", lang)):
        return None, "invalid_post"
    # General discovery remains Chinese. An explicitly watched author's English
    # original is useful evidence for Chinese commentary; a display name or a
    # mention of the author never grants this exception. Preserve original text.
    body = re.sub(r"https?://\S+", "", text)
    watched = handle and handle.casefold() in {h.casefold() for h in settings["watch_accounts"]}
    english_original = (watched and (lang is None or lang.casefold() in {"en", "und"})
                        and re.search(r"[A-Za-z]{2,}", body))
    chinese_original = ((lang is None or lang.casefold() in {"zh", "zh-cn", "zh-tw", "zh-hans", "zh-hant", "und"})
                        and re.search(r"[\u3400-\u9fff]", body))
    if not (chinese_original or english_original):
        return None, "non_chinese"
    if not _scope_matches(text, handle, settings):
        return None, "outside_scope"
    current = {"observed_at": iso(observed), "metrics": metrics}
    observations = [current]
    if (prior and prior["id"] == post_id and prior["author_id"] == author
            and (author is not None or prior["author_handle"].casefold() == handle.casefold())
            and prior["created_at"] == iso(created)):
        before = prior["observations"][-1]
        interval = (observed - parse_date(before["observed_at"])).total_seconds()
        if settings["minimum_sample_minutes"] * 60 <= interval <= 86400:
            observations = [copy.deepcopy(before), current]
    growth = _growth(observations, settings)
    total = sum(metrics[key] for key in INTERACTION_KEYS) if all(metrics[key] is not None for key in INTERACTION_KEYS) else None
    record = {"id": post_id, "url": raw["url"], "text": text, "author_id": author,
            "author_handle": handle, "author_name": name,
            "identity_source": "reader_author_id" if author else "reader_public_handle",
            "created_at": iso(created), "observed_at": iso(observed), "lang": lang,
            "metrics": metrics, "context_complete": bool(complete),
            "context_reason": "complete_original" if complete else "needs_full_text",
            "evidence_scope": EVIDENCE_NOTICE, "observations": observations, "growth": growth,
            "total_interactions": total, "velocity_per_hour": growth["interactions_per_hour"] if growth else None,
            "score": 0.0}
    if raw.get("media"):
        record["media"] = raw["media"]
    return record, None


def _baseline(report):
    return {"observed_at": report["observed_at"],
            "records": [{key: copy.deepcopy(value) for key, value in row.items()
                         if key in BASELINE_RECORD_FIELDS or key == "media"} for row in report["records"]],
            "topics": [{"topic_id": topic["topic_id"], "record_ids": copy.deepcopy(topic["record_ids"])}
                       for topic in report["topics"]]}


def _author_count(records):
    aliases = {}
    for row in records:
        if row["author_id"] and row["author_handle"]:
            aliases.setdefault(row["author_handle"].casefold(), set()).add(row["author_id"])
    identities = set()
    for row in records:
        if row["author_id"]:
            identities.add("id:" + row["author_id"])
        else:
            handle = row["author_handle"].casefold()
            ids = aliases.get(handle, set())
            identities.add("id:" + next(iter(ids)) if len(ids) == 1 else "handle:" + handle)
    return len(identities)


def _discovered(raw, now):
    if not isinstance(raw, list) or len(raw) > MAX_RECORDS:
        raise ValueError("Invalid X index discovery")
    output = []
    for item in raw:
        if not isinstance(item, dict) or sensitive(item):
            raise ValueError("Invalid X index discovery")
        link, title = item.get("url"), item.get("title", item.get("indexed_title", ""))
        parts = urlsplit(link) if isinstance(link, str) else None
        if (not parts or parts.scheme != "https" or parts.hostname not in {"x.com", "www.x.com", "twitter.com", "www.twitter.com"}
                or parts.username or parts.password or parts.port not in (None, 443)
                or parts.query or parts.fragment
                or not re.fullmatch(r"/(?:[A-Za-z0-9_]{1,15}|i/web)/status/[1-9][0-9]{0,24}/?", parts.path)
                or not isinstance(title, str) or len(title) > 300 or CONTROL.search(title)):
            raise ValueError("Invalid X index discovery")
        # Index results never supply tweet text/created_at/counters or become News.
        output.append({"url": link, "title": title, "discovered_at": iso(now),
                       "source": "public_search_index", "evidence_scope": "index_discovery_only"})
    return output


def _collect_cli_sample(cfg, reader, now, previous=None, discussed_topics=None, manual_preview=False):
    now, settings = _now(now), _settings(cfg)
    if type(manual_preview) is not bool:
        raise ValueError("Manual sampling flag must be boolean")
    if manual_preview:
        settings = {**settings, "backend": "agent_reach"}
    if not manual_preview and (not settings["enabled"] or settings["backend"] != "agent_reach"):
        return _empty(settings, now, "disabled")
    report = _empty(settings, now, "sampled", manual_preview=manual_preview)
    try:
        report["connection"] = _connection(now, reader.doctor())
    except Exception:
        report.update(status="connection_unavailable", reason="network_error")
        return report
    if report["connection"]["status"] == "missing_credentials":
        report.update(status="missing_credentials", reason=report["connection"]["reason"])
        return report
    if not report["connection"]["available"]:
        report.update(status="connection_unavailable", reason=report["connection"]["reason"] or "backend_not_installed")
        return report
    checked_previous = validate_cli_report(previous, cfg, now, allow_manual=manual_preview) if previous is not None else None
    checked_previous = checked_previous if checked_previous and checked_previous["status"] == "sampled" else None
    if checked_previous and (parse_date(checked_previous["observed_at"]) >= now
                             or now - parse_date(checked_previous["observed_at"]) > timedelta(hours=24)):
        checked_previous = None
    before = _baseline(checked_previous) if checked_previous else None
    old = {row["id"]: row for row in before["records"]} if before else {}
    history = [] if discussed_topics is None else discussed_topics
    if (not isinstance(history, list) or len(history) > 10000
            or any(not isinstance(topic, str) or not 1 <= len(topic) <= 128 for topic in history)):
        raise ValueError("Invalid X topic history")
    history = sorted(set(history))
    report["baseline"], report["discussed_topic_ids"] = before, history
    options = settings["agent_reach"]
    maximum, limit = options["max_requests"], report["max_results"]
    operations = []
    operations.extend(("search", query) for query in _search_queries(settings, now))
    accounts = settings["watch_accounts"]
    if accounts:
        rotation = int(now.timestamp()) // (options["interval_minutes"] * 60) % len(accounts)
        operations.append(("user_posts", accounts[rotation]))
    refreshing = [row["id"] for row in sorted(checked_previous["records"], key=lambda item: (-item["score"], item["created_at"], item["id"]))
                  if parse_date(row["created_at"]) >= now - timedelta(hours=settings["lookback_hours"])] if before else []
    refreshing = refreshing[:3]
    if refreshing:
        if settings.get("discovery_mode") == "broad":
            operations.insert(min(3, len(operations)), ("lookup", refreshing[:1]))
        else:
            operations.append(("lookup", refreshing))
    counts, found, discoveries = Counter(), {}, []
    try:
        for operation, target in operations:
            if report["requests_attempted"] >= maximum:
                report["partial_sample"] = True
                break
            if operation == "user_posts" and maximum - report["requests_attempted"] < 2:
                report["partial_sample"] = True
                continue
            if operation == "lookup":
                target = [post_id for post_id in target if post_id not in found][:max(0, maximum - report["requests_attempted"])]
                if not target:
                    continue
            output = getattr(reader, operation)(target, max_results=limit)
            if (not isinstance(output, dict) or output.get("status") not in
                    {"ok", "missing_credentials", "unavailable", "rate_limited", "timeout", "invalid_response", "policy_blocked"}
                    or output.get("reason", "") not in CLI_REASON_CODES
                    or not isinstance(output.get("records"), list) or len(output["records"]) > limit):
                raise ValueError("Invalid X reader response")
            attempted, completed = output.get("requests_attempted"), output.get("requests_completed")
            if (type(attempted) is not int or type(completed) is not int or not 0 <= completed <= attempted
                    or attempted > maximum - report["requests_attempted"]):
                raise ValueError("Invalid X reader resource accounting")
            report["requests_attempted"] += attempted
            report["requests_completed"] += completed
            backend_counts = output.get("filter_counts", {})
            if (not isinstance(backend_counts, dict) or not set(backend_counts) <= FILTER_REASONS | {"eligible"}
                    or any(type(count) is not int or not 0 <= count <= 2000 for count in backend_counts.values())):
                raise ValueError("Invalid X reader filter accounting")
            counts.update({key: count for key, count in backend_counts.items() if key != "eligible"})
            discoveries.extend(_discovered(output.get("discoveries", []), now))
            if output["status"] != "ok":
                if discoveries and (output.get("reason") == "index_discovery_only"
                                    or output.get("index_status") == "ok"):
                    continue
                report.update(status="failed", reason=output.get("reason") or "network_error")
                # Fallback discoveries are labeled and never treated as originals.
                if discoveries:
                    report["discoveries"] = discoveries
                return report
            if attempted == 0 or attempted != completed:
                raise ValueError("Unconfirmed X reader request")
            report["returned_count"] += len(output["records"])
            report["partial_sample"] = True  # A bounded search is never exhaustive.
            for raw in output["records"]:
                if not isinstance(raw, dict) or not RAW_RECORD_REQUIRED <= set(raw):
                    raise ValueError("X reader record contract changed")
                observed = parse_date(raw.get("observed_at")) if isinstance(raw, dict) else None
                deadline = now + timedelta(seconds=options["timeout_seconds"] * maximum + 5)
                if observed and observed > deadline:
                    raise ValueError("X observation outside execution bounds")
                observation_limit = max(now, observed) if observed else now
                row, reason = _record(raw, cfg, settings, observation_limit,
                                      old.get(raw.get("id")) if isinstance(raw, dict) else None)
                if reason:
                    counts[reason] += 1
                    continue
                if operation == "lookup" and (row["id"] not in target or row["id"] not in old
                                               or row["created_at"] != old[row["id"]]["created_at"]
                                               or row["author_id"] != old[row["id"]]["author_id"]
                                               or row["author_id"] is None and row["author_handle"].casefold() != old[row["id"]]["author_handle"].casefold()):
                    raise ValueError("X lookup identity changed")
                if row["id"] in found:
                    counts["duplicate_post"] += 1
                else:
                    found[row["id"]] = row
            if operation == "lookup":
                counts["refresh_missing"] += len(set(target) - set(found))
        if report["requests_completed"] == 0 and not discoveries:
            report.update(status="failed", reason="resource_limit")
            return report
        report["discoveries"] = discoveries
        report["filter_counts"] = dict(sorted(counts.items()))
        if discoveries and not found:
            report.update(status="discovery_only", reason="index_discovery_only", observed_at=iso(now))
            return report
        records = sorted(found.values(), key=lambda row: (row["created_at"], row["id"]))
        observed = max([now] + [parse_date(row["observed_at"]) for row in records])
        topics = build_hotspots(records, settings, observed, previous=before, discussed_topics=history)
        scores = {record_id: topic["score"] for topic in topics for record_id in topic["record_ids"]}
        for row in records:
            row["score"] = scores[row["id"]]
        report.update(observed_at=iso(observed), checked_at=iso(observed), records=records, topics=topics, sample_count=len(records),
                      sample_author_count=_author_count(records))
        report["connection"]["online_verified"] = True
        report["connection"]["status"] = "ok"
        report["connection"]["checked_at"] = report["checked_at"]
        return report
    except Exception:
        # Never include external exceptions, stderr, credentials or raw responses.
        report.update(status="failed", reason="invalid_response", records=[], topics=[], sample_count=0,
                      sample_author_count=0, observed_at=None)
        return report


def collect_cli_sample(cfg, reader, now, previous=None, discussed_topics=None, manual_preview=False):
    """Collect with actual finish timestamps; offline tests can inject the clock."""
    report = _collect_cli_sample(cfg, reader, now, previous, discussed_topics, manual_preview)
    if report["status"] == "disabled":
        return report
    started, finished, settings = _now(now), _now(now_utc()), _settings(cfg)
    deadline = started + timedelta(seconds=settings["agent_reach"]["timeout_seconds"] * settings["agent_reach"]["max_requests"] + 5)
    observed = parse_date(report["observed_at"])
    if not started <= finished <= deadline or observed and observed > finished:
        report.update(status="failed", reason="timeout", observed_at=None, records=[], topics=[],
                      sample_count=0, sample_author_count=0)
    report["checked_at"] = iso(finished)
    report["connection"]["checked_at"] = report["checked_at"]
    if report["status"] == "failed":
        report["connection"]["status"] = report["reason"] if report["reason"] in {"rate_limited", "timeout", "invalid_response"} else "unavailable"
        report["connection"]["reason"] = report["reason"]
        report["connection"]["online_verified"] = False
    return report


def _checked_connection(value, checked_at):
    return (isinstance(value, dict) and set(value) == CONNECTION_FIELDS
            and value["backend"] == "agent_reach" and value["status"] in CONNECTION_STATUSES
            and value["reason"] in CLI_REASON_CODES and value["checked_at"] == checked_at
            and all(type(value[key]) is bool for key in ("installed", "available", "credential_present",
                                                       "online_verified", "browser_credentials_accessed"))
            and value["browser_credentials_accessed"] is False
            and all(value[key] is None or isinstance(value[key], str)
                    and re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,3}", value[key])
                    for key in ("version", "supported_version")))


def _same_json(left, right):
    # Python's False == 0 must not permit boolean counters/derived numeric data.
    return json.dumps(left, sort_keys=True, allow_nan=False) == json.dumps(right, sort_keys=True, allow_nan=False)


def validate_cli_report(report, cfg, now, allow_manual=False):
    """Recompute the exact schema and dated evidence; reject all unknown fields."""
    try:
        now, settings = _now(now), _settings(cfg)
        report = sanitize_report_media(report)
        if (not isinstance(report, dict) or set(report) != CLI_REPORT_FIELDS or sensitive(report)
                or len(json.dumps(report, ensure_ascii=False, allow_nan=False).encode()) > MAX_REPORT_BYTES):
            return None
        if report["manual_preview"] is True and allow_manual:
            settings = {**settings, "backend": "agent_reach"}
        scope_hash, fingerprint = _fingerprints(settings)
        checked = parse_date(report["checked_at"])
        if (report["version"] != 2 or type(report["version"]) is not int or report["backend"] != "agent_reach"
                or report["reader"] != settings["agent_reach"]["reader"] or report["source"] != SOURCE
                or report["scope"] != settings["scope"] or report["scope_hash"] != scope_hash
                or report["config_fingerprint"] != fingerprint or report["query"] != _query(settings)
                or report["status"] not in CLI_STATUSES or report["reason"] not in CLI_REASON_CODES
                or type(report["manual_preview"]) is not bool or report["manual_preview"] and not allow_manual
                or not checked or iso(checked) != report["checked_at"] or checked > now
                or report["max_results"] != min(settings["max_results"], MAX_OPERATION_RESULTS)
                or type(report["max_results"]) is not int
                or report["max_requests"] != settings["agent_reach"]["max_requests"]
                or type(report["max_requests"]) is not int
                or report["sample_is_exhaustive"] is not False or type(report["partial_sample"]) is not bool
                or report["scoring_method"] != SCORING_METHOD or report["metric_basis"] != "observed_public_counters_or_null"
                or report["scope_notice"] != SCOPE_NOTICE or report["evidence_notice"] != EVIDENCE_NOTICE
                or report["ai_calls"] != 0 or type(report["ai_calls"]) is not int
                or report["publication_calls"] != 0 or type(report["publication_calls"]) is not int
                or not _checked_connection(report["connection"], report["checked_at"])):
            return None
        for field, maximum in (("requests_attempted", report["max_requests"]),
                               ("requests_completed", report["max_requests"]), ("sample_count", MAX_RECORDS),
                               ("sample_author_count", MAX_RECORDS), ("returned_count", MAX_RECORDS)):
            if type(report[field]) is not int or not 0 <= report[field] <= maximum:
                return None
        if (report["requests_completed"] > report["requests_attempted"]
                or not isinstance(report["records"], list) or len(report["records"]) != report["sample_count"]
                or report["sample_count"] > report["returned_count"]
                or not isinstance(report["topics"], list) or len(report["topics"]) > MAX_RECORDS
                or not isinstance(report["filter_counts"], dict) or not set(report["filter_counts"]) <= FILTER_REASONS
                or any(type(n) is not int or not 0 <= n <= 12000 for n in report["filter_counts"].values())):
            return None
        history = report["discussed_topic_ids"]
        if (not isinstance(history, list) or len(history) > 10000
                or any(not isinstance(topic, str) or not 1 <= len(topic) <= 128 for topic in history)
                or history != sorted(set(history))):
            return None
        observed = parse_date(report["observed_at"])
        successful = report["status"] in {"sampled", "discovery_only"}
        if successful:
            if (not observed or iso(observed) != report["observed_at"] or observed > checked
                    or report["requests_attempted"] < 1 or report["requests_completed"] < 1
                    or report["status"] == "sampled" and report["requests_attempted"] != report["requests_completed"]):
                return None
        elif observed or report["records"] or report["topics"] or report["sample_count"] or report["sample_author_count"]:
            return None
        baseline = report["baseline"]
        previous = None
        old = {}
        if baseline is not None:
            if (not isinstance(baseline, dict) or set(baseline) != {"observed_at", "records", "topics"}
                    or not (before := parse_date(baseline["observed_at"])) or iso(before) != baseline["observed_at"]
                    or before >= checked or checked - before > timedelta(hours=24)
                    or not isinstance(baseline["records"], list) or len(baseline["records"]) > MAX_RECORDS
                    or any(not isinstance(row, dict) or set(row) - {"media"} != BASELINE_RECORD_FIELDS for row in baseline["records"])
                    or not isinstance(baseline["topics"], list)
                    or any(not isinstance(topic, dict) or set(topic) != {"topic_id", "record_ids"} for topic in baseline["topics"])):
                return None
            # Prior records are independently sanitized and their original one/two
            # observations validated; no recursively trusted prior report required.
            for prior in baseline["records"]:
                current, reason = _record(prior, cfg, settings, before)
                if reason or any(not _same_json(current[key], prior[key]) for key in BASELINE_RECORD_FIELDS - {"observations", "growth", "velocity_per_hour"}):
                    return None
                _validate_observations(prior, settings, before)
                old[prior["id"]] = prior
            if len(old) != len(baseline["records"]):
                return None
            # build_hotspots validates the baseline topic partition and identities.
            previous = baseline
        rebuilt = []
        for record in report["records"]:
            if not isinstance(record, dict) or set(record) - {"media"} != CLI_RECORD_FIELDS:
                return None
            current, reason = _record(record, cfg, settings, observed or checked, old.get(record["id"]))
            if reason or any(not _same_json(current[key], record[key]) for key in CLI_RECORD_FIELDS - {"score"}):
                return None
            rebuilt.append(current)
        topics = build_hotspots(rebuilt, settings, observed or checked, previous=previous, discussed_topics=history)
        if not _same_json(topics, report["topics"]):
            return None
        scores = {post_id: topic["score"] for topic in topics for post_id in topic["record_ids"]}
        if (any(type(record["score"]) not in (int, float) or not math.isfinite(record["score"])
                or record["score"] != scores[record["id"]] for record in report["records"])
                or len({record["id"] for record in report["records"]}) != len(report["records"])
                or report["records"] != sorted(report["records"], key=lambda row: (row["created_at"], row["id"]))
                or _author_count(rebuilt) != report["sample_author_count"]):
            return None
        discoveries = report["discoveries"]
        if (not isinstance(discoveries, list) or len(discoveries) > MAX_RECORDS
                or any(not isinstance(item, dict) or set(item) != DISCOVERY_FIELDS for item in discoveries)
                or _discovered(discoveries, checked) != discoveries):
            return None
        if report["status"] == "discovery_only" and (report["records"] or report["topics"] or report["reason"] != "index_discovery_only"):
            return None
        if report["status"] == "sampled" and report["reason"]:
            return None
        if report["status"] == "sampled" and (report["connection"]["status"] != "ok"
                                                 or report["connection"]["online_verified"] is not True
                                                 or report["connection"]["credential_present"] is not True):
            return None
        if report["status"] == "failed" and not report["reason"]:
            return None
        return copy.deepcopy(report)
    except (ValueError, TypeError, KeyError, OverflowError, AttributeError):
        return None


def _validate_observations(record, settings, observed):
    observations = record["observations"]
    if not isinstance(observations, list) or not 1 <= len(observations) <= 2:
        raise ValueError("Invalid X observations")
    last = None
    created = parse_date(record["created_at"])
    for observation in observations:
        if (not isinstance(observation, dict) or set(observation) != {"observed_at", "metrics"}
                or not (date := parse_date(observation["observed_at"])) or iso(date) != observation["observed_at"]
                or not created <= date <= observed or last and date <= last):
            raise ValueError("Invalid X observation date")
        _metrics(observation["metrics"])
        last = date
    if observations[-1] != {"observed_at": record["observed_at"], "metrics": record["metrics"]}:
        raise ValueError("Invalid latest X observation")
    growth = _growth(observations, settings)
    if (not _same_json(record["growth"], growth)
            or not _same_json(record["velocity_per_hour"], growth["interactions_per_hour"] if growth else None)):
        raise ValueError("Invalid derived X growth")


def public_cli_report(report, cfg, now, latest_attempt=None):
    now, settings = _now(now), _settings(cfg)
    saved = validate_cli_report(report, cfg, now, allow_manual=True) if report is not None else None
    attempt = validate_cli_report(latest_attempt, cfg, now, allow_manual=True) if latest_attempt else None
    checked = saved
    if (attempt and (saved is None or attempt["checked_at"] >= saved["checked_at"])
            and (saved is None or saved["status"] != "sampled" or attempt["status"] == "sampled")):
        checked = attempt
    if not checked:
        checked = _empty(settings, now, "invalid_snapshot" if report is not None else "not_sampled")
    if not settings["enabled"] and not checked["manual_preview"]:
        checked = _empty(settings, now, "disabled")
    if (checked["observed_at"] and parse_date(checked["observed_at"]) < now - timedelta(hours=settings["max_snapshot_age_hours"])):
        checked = {**checked, "status": "expired", "records": [], "topics": [],
                   "sample_count": 0, "sample_author_count": 0}
    result = {key: copy.deepcopy(checked[key]) for key in CLI_REPORT_FIELDS - {"baseline", "config_fingerprint", "scope_hash", "discussed_topic_ids"}}
    result["public_posts_created"] = 0
    result["latest_attempt"] = {key: attempt[key] for key in ("status", "reason", "checked_at", "connection")} if attempt else None
    if (attempt and (saved is None or attempt["checked_at"] >= saved["checked_at"]) and attempt["status"] != "sampled"):
        result["connection"] = copy.deepcopy(attempt["connection"])
        result["manual_preview"] = attempt["manual_preview"]
        result["checked_at"] = attempt["checked_at"]
        if checked["status"] != "expired":
            result["status"], result["reason"] = attempt["status"], attempt["reason"]
        if checked["observed_at"]:
            result["last_success_at"] = checked["observed_at"]
    return result


def cli_report_to_news(report, cfg, now):
    now, settings = _now(now), _settings(cfg)
    source = next((src for src in cfg.get("sources", []) if src.get("id") == SOURCE_ID
                   and src.get("kind") == "x_snapshot" and src.get("enabled") is True
                   and src.get("backend") == "agent_reach"), None)
    if not settings["enabled"] or settings["backend"] != "agent_reach" or not source:
        return [], {}
    checked = validate_cli_report(report, cfg, now)
    if (not checked or checked["manual_preview"] or checked["status"] != "sampled"
            or parse_date(checked["observed_at"]) < now - timedelta(hours=settings["max_snapshot_age_hours"])):
        return [], {}
    index = {row["id"]: row for row in checked["records"]}
    news, contexts = [], {}
    watched = {handle.casefold() for handle in settings["watch_accounts"]}
    groups = []
    max_age = min(settings["lookback_hours"], cfg.get("collection", {}).get("max_age_hours", 18))
    for topic in checked["topics"]:
        if not topic["eligible"] or topic["history_match"]:
            continue
        representatives = [index[post_id] for post_id in topic["record_ids"]
                           if index[post_id]["context_complete"] and len(index[post_id]["text"].strip()) >= 40
                           and parse_date(index[post_id]["created_at"]) >= now - timedelta(hours=max_age)]
        if not representatives:
            continue
        # Keep a watched author's original ahead of later commentary. A second
        # author's complete statement supplies context, never independent proof.
        representatives.sort(key=lambda row: (
            (row["author_handle"] or "").casefold() in watched,
            row["created_at"], row["id"]), reverse=True)
        chosen, authors, handles = [], set(), set()
        for row in representatives:
            handle = (row["author_handle"] or "").casefold()
            if ((row["author_id"] and row["author_id"] in authors) or (handle and handle in handles)
                    or any(copied_statement(row["text"], selected["text"]) for selected in chosen)):
                continue
            chosen.append(row)
            authors.add(row["author_id"])
            handles.add(handle)
            if len(chosen) == 2:
                break
        groups.append((topic, chosen))
    # First cover every event; then add supporting originals. The collector's
    # per-source cap must not let one busy conversation crowd out other events.
    for topic, row in [(topic, rows[offset]) for offset in range(2)
                       for topic, rows in groups if len(rows) > offset]:
        author = row["author_handle"] or row["author_id"]
        title = "X 公开作者 " + author + "：" + row["text"].splitlines()[0][:240]
        stable_url = "https://x.com/i/web/status/" + row["id"]
        summary = "作者公开原帖，仅证明作者发言，不是独立事实核验。\n" + row["text"]
        item = asdict(News(digest(stable_url), SOURCE_ID, stable_url, title, summary, row["created_at"],
                           source.get("trust", 0.9), 1, "X公开作者:" + (row["author_id"] or row["author_handle"].casefold()),
                           digest(normalize(title)), normalize_media(row.get("media"), stable_url)))
        news.append(item)
        contexts[item["id"]] = {"full_text": row["text"], "original_url": row["url"],
            "author_id": row["author_id"], "author_handle": row["author_handle"], "author_name": row["author_name"],
            "created_at": row["created_at"], "observed_at": row["observed_at"], "metrics": copy.deepcopy(row["metrics"]),
            "observations": copy.deepcopy(row["observations"]), "growth": copy.deepcopy(row["growth"]),
            "score": topic["score"], "scope": checked["scope"], "scope_hash": checked["scope_hash"],
            "scope_notice": SCOPE_NOTICE, "evidence_scope": EVIDENCE_NOTICE,
            "hotspot_topic_id": topic["topic_id"], "hotspot_topic_ids": [topic["topic_id"]],
            "hotspot": copy.deepcopy(topic),
            "watched_author": (row["author_handle"] or "").casefold() in watched}
        if item["media"]:
            contexts[item["id"]]["media"] = copy.deepcopy(item["media"])
    return news, contexts


def _history(db, cfg, now, exclude_post_id=None):
    topics = set()
    for post in db.recent_posts(now - timedelta(days=cfg.get("retention", {}).get("dedup_days", 3650))):
        if (post.get("id") == exclude_post_id
                or post.get("status") not in {"ready", "sending", "uncertain", "queued", "published"}):
            continue
        raw = post.get("evidence_json")
        if not isinstance(raw, str) or len(raw.encode()) > MAX_REPORT_BYTES:
            continue
        try:
            evidence = json.loads(raw)
            for topic in evidence.get("hotspot_topic_ids", []):
                if isinstance(topic, str) and re.fullmatch(r"xhot-[a-f0-9]{64}", topic):
                    topics.add(topic)
            for item in evidence.get("news", []):
                topic = item.get("x_context", {}).get("hotspot_topic_id") if isinstance(item, dict) else None
                if isinstance(topic, str) and re.fullmatch(r"xhot-[a-f0-9]{64}", topic):
                    topics.add(topic)
        except (ValueError, TypeError, AttributeError):
            continue
    return sorted(topics)


def _load_cli_success(db, cfg, now, for_baseline=False, exclude_post_id=None):
    now, settings = _now(now), _settings(cfg)
    if not settings["enabled"] or settings["backend"] != "agent_reach":
        return None
    cutoff = iso(now - timedelta(hours=24 if for_baseline else settings["max_snapshot_age_hours"]))
    rows = db.rows("SELECT stats_json,started_at,finished_at FROM runs WHERE status=? AND bucket LIKE ? "
                   "AND finished_at>=? AND finished_at<=? ORDER BY finished_at DESC LIMIT 24",
                   ("x_agent_reach_complete", "x-agent-reach:%", cutoff, iso(now)))
    for row in rows:
        raw = row.get("stats_json")
        if not isinstance(raw, str) or len(raw.encode()) > MAX_REPORT_BYTES + 32:
            continue
        try:
            stats = json.loads(raw)
            if not isinstance(stats, dict) or set(stats) != {"x_trends"}:
                continue
            report = validate_cli_report(stats["x_trends"], cfg, now)
            if (not report or report["status"] != "sampled" or report["manual_preview"]
                    or report["observed_at"] < cutoff or not (start := parse_date(row["started_at"]))
                    or not (finish := parse_date(row["finished_at"])) or not start <= parse_date(report["observed_at"]) <= finish
                    or finish - start > timedelta(seconds=settings["agent_reach"]["timeout_seconds"] * settings["agent_reach"]["max_requests"] + 5)):
                continue
            # History may have changed after sampling. Apply current evidence
            # history without deleting original observations or the old run.
            # Occupancy is current state: a failed/cancelled former attempt must
            # not remain blocked solely by the sample's earlier history list.
            history = _history(db, cfg, now, exclude_post_id)
            report["discussed_topic_ids"] = history
            report["topics"] = build_hotspots(report["records"], settings, parse_date(report["observed_at"]),
                                               previous=report["baseline"], discussed_topics=history)
            scores = {post_id: topic["score"] for topic in report["topics"] for post_id in topic["record_ids"]}
            for record in report["records"]:
                record["score"] = scores[record["id"]]
            return validate_cli_report(report, cfg, now)
        except (ValueError, TypeError, KeyError, OverflowError):
            continue
    return None


def load_cli_snapshot(db, cfg, now, *, exclude_post_id=None):
    """A newer failed read blocks X generation while preserving prior evidence."""
    report = _load_cli_success(db, cfg, now, exclude_post_id=exclude_post_id)
    if report is None:
        return None
    latest = db.one("SELECT finished_at FROM runs WHERE status=? AND bucket LIKE ? "
                    "AND finished_at<=? ORDER BY finished_at DESC LIMIT 1",
                    ("x_agent_reach_failed", "x-agent-reach:%", iso(_now(now))))
    if latest and latest.get("finished_at", "") >= report["checked_at"]:
        return None
    return report


def run_cli_tracking(cfg, db, reader, now, run_id=None):
    now, settings = _now(now), _settings(cfg)
    if not settings["enabled"] or settings["backend"] != "agent_reach":
        return _empty(settings, now, "disabled")
    connection = _connection(now)
    with db.tracking_lock() as acquired:
        if not acquired:
            return _empty(settings, now, "concurrent_run_skipped", connection=connection)
        latest = db.one("SELECT finished_at FROM runs WHERE status=? AND bucket LIKE ? "
                        "AND finished_at<=? ORDER BY finished_at DESC LIMIT 1",
                        ("x_agent_reach_failed", "x-agent-reach:%", iso(now)))
        if (latest and (failed := parse_date(latest.get("finished_at")))
                and now - failed < timedelta(minutes=settings["agent_reach"]["failure_cooldown_minutes"])):
            return _empty(settings, now, "cooldown_active", "recent_failure_cooldown", connection=connection)
        scope_hash, _ = _fingerprints(settings)
        interval = settings["agent_reach"]["interval_minutes"] * 60
        bucket = "x-agent-reach:" + str(int(now.timestamp()) // interval) + ":" + scope_hash[:16]
        run_id = run_id or str(uuid.uuid4())
        # This function is only called after the cloud/live gates. Record an
        # unavailable environment too, including within a previously successful
        # sampling bucket, so stale success cannot authorize new content.
        try:
            connection = _connection(now, reader.doctor())
        except Exception:
            connection = {**_connection(now), "status": "unavailable", "reason": "network_error"}
        if not connection["available"]:
            status = "missing_credentials" if connection["status"] == "missing_credentials" else "connection_unavailable"
            report = _empty(settings, now, status, connection["reason"] or "backend_not_installed", connection=connection)
            finished = _now(now_utc())
            report["checked_at"] = iso(finished)
            report["connection"]["checked_at"] = report["checked_at"]
            # A fail--recover--fail cycle can occur within one long interval.
            # Each real unavailable attempt needs its own marker; neither a
            # prior bucket nor a reused GitHub run ID may swallow the failure.
            marker_id = str(uuid.uuid4())
            if db.start_run(marker_id, bucket + ":unavailable:" + marker_id, now):
                db.finish_run(marker_id, "x_agent_reach_failed", finished, {"x_trends": report}, report["reason"])
            return report
        if not db.start_run(run_id, bucket, now):
            return _empty(settings, now, "duplicate_sample_skipped", connection=connection)
        previous = _load_cli_success(db, cfg, now, for_baseline=True)
        report = collect_cli_sample(cfg, reader, now, previous=previous, discussed_topics=_history(db, cfg, now))
        successful = report["status"] in {"sampled", "discovery_only"}
        finished = max(now, parse_date(report["checked_at"]))
        db.finish_run(run_id, "x_agent_reach_complete" if successful else "x_agent_reach_failed", finished,
                      {"x_trends": report}, None if successful else report["reason"])
        return report
