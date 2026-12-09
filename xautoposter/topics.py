"""Conservative, explainable topic grouping over bounded social observations.

Scores describe the supplied sample, never whole-platform heat or truth. There
is no model/tool execution here. Source posts cannot supply trusted event keys;
manual grouping overrides must come from authenticated console policy.
"""

from collections import defaultdict
from datetime import UTC, datetime
import hashlib
import json
import math
import re
import unicodedata

from .tikhub import METRICS, PLATFORMS, SocialPost, _epoch

RANKING_VERSION = "social-topics-1"


class TopicError(ValueError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _normalized(value):
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", value).casefold())


def _iso(value):
    return datetime.fromtimestamp(value, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _body(post):
    return post.get("text") or post.get("body") or ""


def _author(post):
    author = post.get("author")
    if isinstance(author, dict):
        return {"id": author.get("id") or "", "name": author.get("name") or "",
                "handle": author.get("handle") or ""}
    return {"id": post.get("author_id") or "", "name": post.get("author_name") or author or "",
            "handle": post.get("author_handle") or ""}


def _validate(post):
    if isinstance(post, SocialPost):
        post = post.as_dict()
    if not isinstance(post, dict) or post.get("platform") not in PLATFORMS:
        raise TopicError("invalid_source")
    external_id = post.get("external_id")
    if not isinstance(external_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", external_id):
        raise TopicError("invalid_source_identity")
    expected_id = post["platform"] + ":" + external_id
    if post.get("id", expected_id) != expected_id:
        raise TopicError("source_identity_conflict")
    post = {**post, "id": expected_id}
    if (not isinstance(post.get("title", ""), str)
            or any(k in post and not isinstance(post[k], str) for k in ("text", "body"))):
        raise TopicError("invalid_source_content")
    if len(post.get("title", "")) > 2000 or len(_body(post)) > 100000:
        raise TopicError("source_size_limit")
    if not post.get("title") and not _body(post):
        raise TopicError("source_content_missing")
    return post


def _heat(post):
    values = post.get("metrics", {})
    if not isinstance(values, dict):
        return None
    # Compare only within one platform; views never directly compete with votes.
    weights = {"likes": 1.0, "comments": 1.3, "shares": 1.5, "bookmarks": 1.2, "views": 0.25}
    observed = [(math.log1p(v), weights[k]) for k in METRICS
                if type(v := values.get(k)) in (int, float) and math.isfinite(v) and 0 <= v <= 10**15]
    return sum(v * w for v, w in observed) / sum(w for _, w in observed) if observed else None


def _growth(old, new):
    before, after = _epoch(old.get("observed_at")), _epoch(new.get("observed_at"))
    if before is None or after is None or after <= before:
        return None
    a, b = old.get("metrics") or {}, new.get("metrics") or {}
    compared = []
    for key in METRICS:
        x, y = a.get(key), b.get(key)
        if (type(x) in (int, float) and type(y) in (int, float)
                and math.isfinite(x) and math.isfinite(y) and 0 <= x <= y <= 10**15):
            compared.append(math.log1p((y - x) / max(1, x)) / ((after - before) / 3600))
    return sum(compared) / len(compared) if compared else None


def _config(config):
    config = dict(config or {})
    if set(config) - {"ttl_seconds", "evergreen_ttl_seconds", "relevant_terms", "blocked_source_ids",
                      "blocked_topic_ids", "pinned_topic_ids", "manual_groups", "evergreen_groups"}:
        raise TopicError("invalid_topic_config")
    for key, default in (("ttl_seconds", 72 * 3600), ("evergreen_ttl_seconds", 30 * 86400)):
        value = config.get(key, default)
        if type(value) is not int or not 3600 <= value <= 90 * 86400:
            raise TopicError("invalid_topic_config")
        config[key] = value
    for key in ("relevant_terms", "blocked_source_ids", "blocked_topic_ids", "pinned_topic_ids", "evergreen_groups"):
        value = config.get(key, [])
        if (not isinstance(value, (list, tuple, set)) or len(value) > 1000
                or any(not isinstance(t, str) or len(t) > 300 for t in value)):
            raise TopicError("invalid_topic_config")
        config[key] = list(value)
    groups = config.get("manual_groups", {})
    if (not isinstance(groups, dict) or len(groups) > 1000
            or any(not isinstance(k, str) or not isinstance(v, str) or not 1 <= len(v) <= 200
                   for k, v in groups.items())):
        raise TopicError("invalid_topic_config")
    config["manual_groups"] = groups
    return config


def build_topics(posts, *, now, history=(), config=None):
    """Return JSON-safe topic records, each with stable id/label/source_ids.

    ``posts`` may include multiple immutable metric snapshots of each source;
    only the most recent text is used, and growth requires two timed snapshots.
    ``history`` holds previous topic records (including coverage and revisions).
    Console-only ``manual_groups`` maps source ids to an explicit group key.
    Unknown timestamps/author/body remain missing and block a writable evidence
    pack; another source may still make the topic usable as attributed discussion.
    """
    stamp = _epoch(now)
    if stamp is None:
        raise TopicError("invalid_observation_time")
    if not isinstance(posts, (list, tuple)) or len(posts) > 10000:
        raise TopicError("source_count_limit")
    config = _config(config)
    snapshots = defaultdict(list)
    for candidate in posts:
        post = _validate(candidate)
        if post["id"] not in config["blocked_source_ids"]:
            snapshots[post["id"]].append(post)
    latest, growth = [], {}
    for source_id, values in snapshots.items():
        values.sort(key=lambda p: _epoch(p.get("observed_at")) or 0)
        latest.append(values[-1])
        growth[source_id] = _growth(values[-2], values[-1]) if len(values) >= 2 else None
    latest.sort(key=lambda p: p["id"])
    # Per-platform percentiles are relative to this finite observation window.
    platform_heats = defaultdict(list)
    for post in latest:
        heat = _heat(post)
        if heat is not None:
            platform_heats[post["platform"]].append(heat)
    groups = defaultdict(list)
    for post in latest:
        label = _normalized(post.get("title") or "")
        body = _normalized(_body(post))
        if post["id"] in config["manual_groups"]:
            key = "manual:" + config["manual_groups"][post["id"]]
        elif len(label) >= 12:
            # Exact meaningful title only. Company/entity overlap cannot merge events.
            date = _epoch(post.get("published_at"))
            date_bucket = datetime.fromtimestamp(date, UTC).strftime("%Y-%m-%d") if date is not None else "unknown"
            key = "title:" + label + ":" + date_bucket
        elif len(body) >= 48:
            key = "text:" + _hash(body)
        else:
            key = "source:" + post["id"]
        groups[key].append(post)
    if not isinstance(history, (list, tuple)) or len(history) > 10000:
        raise TopicError("invalid_topic_history")
    previous = {t["id"]: t for t in history if isinstance(t, dict) and isinstance(t.get("id"), str)}
    topics = []
    for key, sources in groups.items():
        topic_id = "topic_" + _hash(key)[:32]
        old = previous.get(topic_id, {})
        content_version = _hash(json.dumps(
            [(s["id"], s.get("content_hash") or _hash(s.get("title", "") + "\n" + _body(s)),
              s.get("published_at"), _author(s), s.get("url"), s.get("content_type"),
              s.get("transcript")) for s in sources],
            sort_keys=True, ensure_ascii=False,
        ))
        old_version = old.get("version", 0)
        if type(old_version) is not int or not 0 <= old_version <= 10**9:
            old_version = 0
        version = old_version if old.get("content_version") == content_version else old_version + 1
        published = [_epoch(s.get("published_at")) for s in sources]
        valid_times = [t for t in published if t is not None]
        # New resharing does not extend the validity of the earliest event evidence.
        event_at = min(valid_times) if valid_times else None
        ttl = config["evergreen_ttl_seconds"] if key in config["evergreen_groups"] else config["ttl_seconds"]
        fresh_until = event_at + ttl if event_at is not None else None
        percentiles, completeness, rates = [], [], []
        usable, identities, evidence, reasons, missing = [], set(), [], [], []
        for source in sources:
            heat = _heat(source)
            peers = platform_heats[source["platform"]]
            if heat is not None:
                if len(peers) >= 2:
                    percentiles.append((sum(h < heat for h in peers)
                                        + 0.5 * (sum(h == heat for h in peers) - 1)) / (len(peers) - 1))
                else:
                    percentiles.append(0.5)
                    reasons.append("heat_small_sample:" + source["platform"])
            if growth[source["id"]] is not None:
                rates.append(min(1.0, growth[source["id"]]))
            author = _author(source)
            known_author = bool(author["id"] or author["name"] or author["handle"])
            body = _body(source)
            text_complete = bool(body) and (source.get("content_type") != "video" or bool(source.get("transcript")))
            valid_time = _epoch(source.get("published_at"))
            source_missing = list(source.get("missing") or [])
            for field, exists in (("author", known_author), ("body", text_complete),
                                  ("published_at", valid_time is not None), ("original_url", bool(source.get("url")))):
                if not exists and field not in source_missing:
                    source_missing.append(field)
            completeness.append(sum((known_author, text_complete, valid_time is not None, bool(source.get("url")))) / 4)
            # Copy/paste sources are one evidence origin, even across platforms.
            origin = _normalized(body) if len(_normalized(body)) >= 30 else source["id"]
            identities.add(_hash(origin))
            valid = (known_author and text_complete and valid_time is not None
                     and valid_time <= stamp + 300 and bool(source.get("url")))
            if valid:
                usable.append(source["id"])
            evidence.append({"source_id": source["id"], "platform": source["platform"],
                             "url": source.get("url", ""), "author": author,
                             "title": source.get("title", ""), "excerpt": body[:6000],
                             "published_at": source.get("published_at"),
                             "observed_at": source.get("observed_at"),
                             "content_hash": source.get("content_hash") or _hash(body),
                             "missing": source_missing, "usable": valid,
                             "untrusted_content": True})
        if not rates:
            missing.append("growth_requires_second_observation")
        if not percentiles:
            missing.append("engagement_metrics")
        if event_at is None:
            missing.append("event_time")
        if not usable:
            missing.append("usable_evidence")
        expired = fresh_until is None or fresh_until <= stamp or event_at > stamp + 300
        covered = old.get("status") in ("published", "submitted", "scheduled") or old.get("covered") is True
        blocked = topic_id in config["blocked_topic_ids"]
        combined = " ".join(s.get("title", "") + " " + _body(s) for s in sources).casefold()
        terms = config["relevant_terms"]
        relevance = min(1, sum(t.casefold() in combined for t in terms) / max(1, len(terms))) if terms else 0.5
        freshness = max(0, min(1, (fresh_until - stamp) / ttl)) if fresh_until is not None else 0
        components = {"heat_percentile": sum(percentiles) / len(percentiles) if percentiles else 0,
                      "growth": sum(rates) / len(rates) if rates else None,
                      "freshness": freshness, "relevance": relevance,
                      "completeness": sum(completeness) / len(completeness),
                      "independent_evidence": min(1, len(identities) / 3)}
        score = 100 * (0.25 * components["heat_percentile"] + 0.10 * (components["growth"] or 0)
                       + 0.25 * freshness + 0.15 * relevance + 0.15 * components["completeness"]
                       + 0.10 * components["independent_evidence"])
        reasons.extend(["finite_sample_percentiles", "manual_group" if key.startswith("manual:") else "exact_event_group",
                        "attributed_discussion_only", "hotness_is_not_verification"])
        if len(identities) < len(sources):
            reasons.append("copied_sources_not_independent")
        if expired:
            reasons.append("evidence_expired_or_time_unknown")
        if covered:
            reasons.append("event_already_covered")
        if blocked:
            reasons.append("owner_blocked")
        observed = [_epoch(s.get("observed_at")) for s in sources]
        observed = [t for t in observed if t is not None]
        first_seen = min(observed) if observed else stamp
        if _epoch(old.get("first_seen")) is not None:
            first_seen = min(first_seen, _epoch(old["first_seen"]))
        label = next((s.get("title") for s in sources if s.get("title")), _body(sources[0])[:100])
        topics.append({"id": topic_id, "version": max(1, version), "content_version": content_version,
                       "label": label, "title": label, "category": "discussion",
                       "source_ids": [s["id"] for s in sources], "source_count": len(sources),
                       "independent_source_count": len(identities), "first_seen": _iso(first_seen),
                       "observed_at": _iso(max(observed) if observed else stamp),
                       "event_at": _iso(event_at) if event_at is not None else None,
                       "fresh_until": _iso(fresh_until) if fresh_until is not None else None,
                       "rank": round(max(0, min(100, score)), 3), "score_components": components,
                       "ranking_version": RANKING_VERSION, "ranked_at": _iso(stamp),
                       "reasons": sorted(set(reasons)), "missing": missing,
                       "writable": bool(usable) and not (expired or covered or blocked),
                       "pinned": topic_id in config["pinned_topic_ids"],
                       "claim_mode": "attributed_discussion", "covered": covered,
                       "evidence": {"version": max(1, version), "source_excerpts": evidence,
                                    "untrusted_content": True, "facts_verified": False}})
    return sorted(topics, key=lambda t: (not t["pinned"], -t["rank"], t["id"]))
