"""Deterministic event groups and evidence-bounded X candidate signals.

All inputs are data, never instructions. This module has no network, database,
credentials, model, process or publisher access. ``score`` is a local candidate
priority, not platform popularity; unknown counters/growth remain ``None``.
Related records need a shared concrete link or substantial text similarity with
specific shared anchors. A coin name/keyword alone never establishes an event.
"""

import math
import re
import unicodedata
from datetime import UTC, timedelta
from difflib import SequenceMatcher
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .security import sensitive
from .util import digest, iso, parse_date

METRIC_KEYS = ("likes", "reposts", "replies", "quotes", "views")
INTERACTION_KEYS = METRIC_KEYS[:4]
TOPIC_FIELDS = {
    "topic_id", "label", "record_ids", "independent_authors", "score",
    "score_components", "signals", "discussion_growth", "history_match",
    "tracking_state", "eligible", "reason_codes",
}
COMPONENT_LIMITS = {
    "relevance": 20, "freshness": 15, "interactions": 20,
    "independent_discussion": 15, "interaction_growth": 10,
    "primary_statement": 5, "novelty": 10, "discussion_value": 5,
}
SIGNALS = {
    "high_observed_interactions", "fast_observed_interaction_growth",
    "independent_discussion", "more_observed_authors",
    "missing_interaction_data", "growth_not_observed", "limited_sample_only",
}
REASON_CODES = {
    "irrelevant", "incomplete_original", "insufficient_text", "advertising",
    "already_discussed", "missing_interaction_data", "growth_not_observed",
    "single_independent_author", "copied_statements_collapsed",
    "heuristic_event_group", "unverified_platform_trend", "non_original_statement",
}
HANDLE = re.compile(r"[A-Za-z0-9_]{1,15}")
POST_ID = re.compile(r"[1-9][0-9]{0,24}")
TOPIC_ID = re.compile(r"xhot-[a-f0-9]{64}")
URL_RE = re.compile(r"https?://[^\s<>\"\u3000]+", re.I)
EN_TOKEN = re.compile(r"(?<![a-z0-9])[a-z][a-z0-9_-]{2,39}(?![a-z0-9])")
NUMBER_TOKEN = re.compile(r"(?<!\d)\d+(?:\.\d+)?(?:%|％)?(?!\d)")
HAN_RUN = re.compile(r"[\u3400-\u9fff]{3,}")
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# Non-event terms are removed from anchor matching, not from original evidence.
GENERIC = {
    "bitcoin", "ethereum", "btc", "eth", "web3", "crypto", "token", "blockchain",
    "about", "this", "that", "with", "from", "have", "will", "just", "today",
    "people", "project", "update", "thread", "http", "https", "com",
    "比特币", "以太坊", "加密货", "密货币", "区块链", "互联网", "大家都",
    "我觉得", "就是说", "这件事", "这个项", "个项目", "有意思", "不知道",
}
AD_RE = re.compile(
    r"邀请码|邀请链接|返佣|返利链接|私信领|私訊領|加群领|加群領|"
    r"稳赚|穩賺|保本收益|保证收益|保證收益|(?<!\w)(?:referral|guaranteed returns)(?!\w)", re.I,
)

# These are combinations of solicitation signals, not topic exclusions. A
# product launch, personal diary or account of spam remains discussable.
PROFILE_HEIGHT = re.compile(r"(?<!\d)\d{2,3}\s*(?:cm|厘米|公分)(?![a-z])", re.I)
PROFILE_WEIGHT = re.compile(r"(?<!\d)\d{2,3}\s*(?:kg|公斤|千克|斤)(?![a-z])", re.I)
PROFILE_INVITATIONS = (
    re.compile(r"想认识|想認識|找个聊|找個聊|认识一个|認識一個"),
    re.compile(r"期待遇见|期待遇見|有趣的你|聊得来|聊得來"),
)
TRANSACTIONAL_OFFER = re.compile(r"限时优惠|限時優惠|全网最低|全網最低|招代理|招代理商|招商加盟|付费进群|付費進群")
TRANSACTIONAL_CONTACT = re.compile(
    r"私信(?:我)?(?:咨询|咨詢|购买|購買|下单|下單)|"
    r"联系(?:我|客服)|聯繫(?:我|客服)|添加(?:微信|客服)|"
    r"点击(?:链接)?(?:购买|下单)|點擊(?:連結)?(?:購買|下單)"
)
DISCUSSION_FRAME = re.compile(r"网友|網友|骗子|騙子|骗局|騙局|诈骗|詐騙|话术|話術|识别|識別|套路|模板|模版|别信|別信|警惕")
QUOTED_SPANS = re.compile(r'“[^”]*”|「[^」]*」|『[^』]*』|"[^"\n]*"')


def _normalized(text):
    value = unicodedata.normalize("NFKC", text).casefold()
    return "".join(ch for ch in value if unicodedata.category(ch) != "Cf")


def _body(text):
    return "".join(ch for ch in _normalized(URL_RE.sub("", text)) if ch.isalnum())


def is_low_information_promotion(text):
    """Conservatively reject explicit solicitation, without judging its truth.

    No account identities, engagement counters or broad topic lists are used
    to infer advertising during collection.
    The existing explicit referral/profit exclusion remains in force.
    """
    value = _normalized(text)
    if AD_RE.search(value):
        return True
    body = URL_RE.sub("", value)
    if len(_body(body)) > 240 or DISCUSSION_FRAME.search(body):
        return False
    # Reporting/criticising a quoted advertisement is not itself solicitation.
    # Unclear quoted offers are left for the existing independent audit.
    body = QUOTED_SPANS.sub("", body)
    profile_pitch = (PROFILE_HEIGHT.search(body) and PROFILE_WEIGHT.search(body)
                     and all(pattern.search(body) for pattern in PROFILE_INVITATIONS))
    return bool(profile_pitch or TRANSACTIONAL_OFFER.search(body) and TRANSACTIONAL_CONTACT.search(body))


def copied_statement(left, right):
    """Whether originals repeat a statement; never independent corroboration.

    Exact/cosmetic copies collapse. Template solicitation gets a bounded sequence
    comparison so changing short place names cannot manufacture independent
    discussion. Other lexical differences are preserved: even a short changed
    suffix can be an independent fact or opposing opinion after a shared quote.
    This is heuristic de-weighting, not complete detection of coordinated copies.
    """
    return _copied_features(_copy_features(left), _copy_features(right))


def _copy_features(text):
    body = _body(text)
    return {"body": body, "grams": _shingles(body),
            "promotion": is_low_information_promotion(text)}


def _copied_features(left, right):
    a, b = left["body"], right["body"]
    if a == b:
        return True
    # Bound worst-case work for arbitrary public text. Longer exact copies are
    # still handled above; do not infer equivalence from long shared passages.
    if (left["promotion"] and right["promotion"] and 24 <= min(len(a), len(b))
            and max(len(a), len(b)) <= 512):
        match = SequenceMatcher(None, a, b, autojunk=False)
        if (match.ratio() >= 0.82
                and all(max(i2 - i1, j2 - j1) <= 6
                        for kind, i1, i2, j1, j2 in match.get_opcodes() if kind != "equal")):
            return True
    return False


def _shingles(value):
    return {value[i:i + 3] for i in range(max(0, len(value) - 2))}


def _similarity(a, b):
    left, right = _shingles(a), _shingles(b)
    return len(left & right) / len(left | right) if left and right else 0.0


def _literal(word, text):
    value = _normalized(word)
    if value.isascii() and value.replace(" ", "").isalnum():
        return bool(re.search(r"(?<![a-z0-9_])" + re.escape(value) + r"(?![a-z0-9_])", text))
    return value in text


def _links(text):
    links = set()
    for raw in URL_RE.findall(text):
        try:
            parts = urlsplit(raw.rstrip(".,;:!?，。；：！？）)]}"))
            host = (parts.hostname or "").lower()
            if (parts.scheme != "https" or not host or parts.username or parts.password
                    or parts.port not in (None, 443) or host in {"t.co", "bit.ly", "tinyurl.com"}
                    or parts.path in ("", "/") or len(raw) > 2048):
                continue
            query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                     if not k.lower().startswith("utm_") and k.lower() not in {"ref", "s", "t"}]
            links.add(urlunsplit(("https", host, parts.path.rstrip("/"), urlencode(sorted(query)), "")))
        except (ValueError, TypeError):
            continue
    return links


def _anchors(text, settings):
    text = _normalized(URL_RE.sub("", text))
    generic = GENERIC | {_normalized(word) for word in settings.get("keywords", [])}
    words = set(EN_TOKEN.findall(text)) | set(NUMBER_TOKEN.findall(text))
    han = set()
    for run in HAN_RUN.findall(text):
        han.update(_shingles(run))
    return {word for word in words | han if word not in generic}


class _Features:
    """Per-call memoization; originals/counters are never retained globally."""

    def __init__(self, settings):
        self.settings, self.rows = settings, {}

    def get(self, row):
        key = id(row)
        if key not in self.rows:
            self.rows[key] = {**_copy_features(row["text"]), "links": _links(row["text"]),
                              "anchors": _anchors(row["text"], self.settings)}
        return self.rows[key]


def _same_event(a, b, features):
    if a["id"] == b["id"]:
        return True
    left, right = features.get(a), features.get(b)
    if left["links"] & right["links"]:
        return True
    if min(len(left["body"]), len(right["body"])) < 24:
        return False
    overlap = left["anchors"] & right["anchors"]
    union = left["grams"] | right["grams"]
    similarity = len(left["grams"] & right["grams"]) / len(union) if union else 0
    # Complete-link groups below prevent an unrelated A--B--C chain from merging.
    return len(overlap) >= 4 and similarity >= 0.38


def _checked_records(records, settings, now):
    if (not isinstance(records, list) or len(records) > 400 or sensitive(records)
            or sum(len(row.get("text", "")) for row in records
                   if isinstance(row, dict) and isinstance(row.get("text"), str)) > 2_000_000):
        raise ValueError("Invalid hotspot records")
    output, seen = [], {}
    for row in records:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not POST_ID.fullmatch(row["id"]):
            raise ValueError("Invalid hotspot record")
        if row["id"] in seen:
            if row != seen[row["id"]]:
                raise ValueError("Conflicting hotspot record")
            continue
        text = row.get("text")
        if not isinstance(text, str) or not 1 <= len(text) <= 25000 or CONTROL.search(text):
            raise ValueError("Invalid hotspot evidence")
        author_id, handle = row.get("author_id"), row.get("author_handle")
        if (author_id is not None and (not isinstance(author_id, str) or not POST_ID.fullmatch(author_id))
                or handle is not None and (not isinstance(handle, str) or not HANDLE.fullmatch(handle))
                or author_id is None and handle is None):
            raise ValueError("Invalid hotspot author")
        try:
            link = urlsplit(row["url"])
            valid_path = re.fullmatch(r"/(?:[A-Za-z0-9_]{1,15}|i/web)/status/" + re.escape(row["id"]) + r"/?", link.path)
            if (link.scheme != "https" or link.hostname not in {"x.com", "www.x.com"}
                    or link.username or link.password or link.port not in (None, 443)
                    or link.query or link.fragment or not valid_path):
                raise ValueError("Invalid hotspot original link")
        except (ValueError, TypeError, KeyError):
            raise ValueError("Invalid hotspot original link") from None
        created, observed = parse_date(row.get("created_at")), parse_date(row.get("observed_at"))
        if (not created or not observed or not created <= observed <= now
                or created < now - timedelta(hours=settings["lookback_hours"])):
            raise ValueError("Invalid hotspot observation time")
        metrics = row.get("metrics")
        if (not isinstance(metrics, dict) or set(metrics) != set(METRIC_KEYS)
                or any(n is not None and (type(n) is not int or not 0 <= n <= 10**15) for n in metrics.values())
                or type(row.get("context_complete")) is not bool):
            raise ValueError("Invalid hotspot metrics")
        if any(field in row and type(row[field]) is not bool for field in ("is_reply", "is_quote", "is_repost")):
            raise ValueError("Invalid hotspot original status")
        observations = row.get("observations", [])
        if not isinstance(observations, list) or len(observations) > 2:
            raise ValueError("Invalid hotspot baseline")
        prior_time = None
        for observation in observations:
            date = parse_date(observation.get("observed_at")) if isinstance(observation, dict) else None
            counters = observation.get("metrics") if isinstance(observation, dict) else None
            if (not date or not created <= date <= observed or prior_time and date <= prior_time
                    or not isinstance(counters, dict) or set(counters) != set(METRIC_KEYS)
                    or any(n is not None and (type(n) is not int or not 0 <= n <= 10**15) for n in counters.values())):
                raise ValueError("Invalid hotspot baseline")
            prior_time = date
        if observations and (parse_date(observations[-1]["observed_at"]) != observed
                             or observations[-1]["metrics"] != metrics):
            raise ValueError("Invalid latest hotspot observation")
        seen[row["id"]] = row
        output.append(row)
    return sorted(output, key=lambda row: (row["created_at"], row["id"]))


def _groups(records, features):
    groups = []
    for row in records:
        match = next((group for group in groups
                      if all(_same_event(row, member, features) for member in group)), None)
        if match is None:
            groups.append([row])
        else:
            match.append(row)
    return groups


def _identity(row, aliases):
    if row.get("author_id"):
        return "id:" + row["author_id"]
    handle = row["author_handle"].casefold()
    return "id:" + aliases[handle] if handle in aliases else "handle:" + handle


def _independent(group, aliases, features):
    independent, authors, bodies = [], set(), []
    for row in sorted(group, key=lambda row: (row["created_at"], row["id"])):
        if any(row.get(field) is True for field in ("is_reply", "is_quote", "is_repost")):
            continue
        author, data = _identity(row, aliases), features.get(row)
        if author in authors or any(_copied_features(data, old) for old in bodies):
            continue
        authors.add(author)
        bodies.append(data)
        independent.append(row)
    return independent, authors


def _total(metrics):
    return sum(metrics[k] for k in INTERACTION_KEYS) if all(metrics[k] is not None for k in INTERACTION_KEYS) else None


def _velocity(row, settings):
    observations = row.get("observations", [])
    if len(observations) != 2:
        return None
    before, current = observations
    interval = (parse_date(current["observed_at"]) - parse_date(before["observed_at"])).total_seconds() / 60
    if not settings["minimum_sample_minutes"] <= interval <= 1440:
        return None
    a, b = before["metrics"], current["metrics"]
    if any(a[k] is None or b[k] is None or b[k] < a[k] for k in INTERACTION_KEYS):
        return None
    # Views are optional and never substituted for the four interaction counters.
    return sum(b[k] - a[k] for k in INTERACTION_KEYS) * 60 / interval


def _label(group):
    text = group[0]["text"]
    return re.sub(r"\s+", " ", URL_RE.sub("", text)).strip()[:100] or "公开原帖讨论"


def _initial_id(group):
    shared_links = set.intersection(*[_links(row["text"]) for row in group])
    if shared_links:
        # A concrete event URL can preserve identity beyond the previous sample.
        return "xhot-" + digest("x-event-link:" + min(shared_links))
    return "xhot-" + digest("x-event:" + _body(group[0]["text"]))


def _previous_groups(previous, settings, now, features):
    if previous is None:
        return []
    if not isinstance(previous, dict) or not (observed := parse_date(previous.get("observed_at"))):
        raise ValueError("Invalid previous hotspot sample")
    if not observed < now or now - observed > timedelta(hours=24):
        return []
    # Validate against its own actual observation time: an older valid record may
    # have just left today's window and still prove a previous sample baseline.
    records = _checked_records(previous.get("records"), settings, observed)
    by_id = {row["id"]: row for row in records}
    topics = previous.get("topics")
    if topics is None:
        return [(_initial_id(group), group, observed) for group in _groups(records, features)]
    if not isinstance(topics, list) or len(topics) > 400:
        raise ValueError("Invalid previous hotspot groups")
    result, used = [], set()
    for topic in topics:
        topic_id = topic.get("topic_id") if isinstance(topic, dict) else None
        ids = topic.get("record_ids") if isinstance(topic, dict) else None
        if (not isinstance(topic_id, str) or not TOPIC_ID.fullmatch(topic_id)
                or not isinstance(ids, list) or not ids
                or any(not isinstance(post_id, str) for post_id in ids) or len(ids) != len(set(ids))
                or any(post_id not in by_id or post_id in used for post_id in ids)):
            raise ValueError("Invalid previous hotspot group")
        group = [by_id[post_id] for post_id in ids]
        if not all(_same_event(a, b, features) for a in group for b in group):
            raise ValueError("Invalid previous hotspot event")
        used.update(ids)
        result.append((topic_id, group, observed))
    if used != set(by_id):
        raise ValueError("Incomplete previous hotspot grouping")
    return result


def build_hotspots(records, settings, now, previous=None, discussed_topics=None):
    """Return bounded, deterministic topic dictionaries from validated originals.

    ``previous`` is a validated earlier successful report (same scope); only its
    real records/times and stable topic identities are used, never saved scores.
    ``discussed_topics`` contains persisted topic identities, not source claims.
    Unknown interaction/growth components are null. The total is the sum of
    known priority components and cannot be interpreted as measured popularity.
    Missing metrics do not alone exclude a complete, relevant new statement.
    """
    if getattr(now, "tzinfo", None) is None or now.utcoffset() is None:
        raise ValueError("Hotspot time must include a timezone")
    now = now.astimezone(UTC)
    if (not isinstance(settings, dict) or not isinstance(settings.get("keywords"), list)
            or len(settings["keywords"]) > 20
            or any(not isinstance(word, str) or not 1 <= len(word) <= 40 for word in settings["keywords"])
            or not isinstance(settings.get("watch_accounts"), list) or len(settings["watch_accounts"]) > 30
            or any(not isinstance(account, str) or not HANDLE.fullmatch(account) for account in settings["watch_accounts"])
            or sensitive(settings)):
        raise ValueError("Invalid hotspot settings")
    for field, default in (("lookback_hours", 18), ("minimum_sample_minutes", 10),
                           ("min_interactions", 20), ("min_velocity_per_hour", 10)):
        value = settings.get(field, default)
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            raise ValueError("Invalid hotspot threshold")
    settings = {"lookback_hours": 18, "minimum_sample_minutes": 10, "min_interactions": 20,
                "min_velocity_per_hour": 10, **settings}
    history = [] if discussed_topics is None else discussed_topics
    if (not isinstance(history, list) or len(history) > 10000
            or any(not isinstance(item, str) or not 1 <= len(item) <= 128 for item in history)):
        raise ValueError("Invalid discussed hotspot history")
    history = set(history)
    records = _checked_records(records, settings, now)
    features = _Features(settings)
    before = _previous_groups(previous, settings, now, features)
    aliases = {}
    ambiguous = set()
    for row in records + [row for _, group, _ in before for row in group]:
        if row.get("author_id") and row.get("author_handle"):
            handle = row["author_handle"].casefold()
            if handle in aliases and aliases[handle] != row["author_id"]:
                ambiguous.add(handle)
            aliases[handle] = row["author_id"]
    for handle in ambiguous:
        aliases.pop(handle, None)
    topics, used_before = [], set()
    for group in _groups(records, features):
        independent, authors = _independent(group, aliases, features)
        # Never merge two former distinct events through a newly generic bridge.
        matches = [(topic_id, old, observed) for topic_id, old, observed in before
                   if topic_id not in used_before
                   and any(a["id"] == b["id"] for a in group for b in old)]
        if not matches:
            matches = [(topic_id, old, observed) for topic_id, old, observed in before
                       if topic_id not in used_before
                       and all(_same_event(a, b, features) for a in group for b in old)]
        prior = matches[0] if len(matches) == 1 else None
        topic_id = prior[0] if prior else _initial_id(group)
        if prior:
            used_before.add(topic_id)
        normalized = [_normalized(row["text"]) for row in group]
        keyword_hits = {word for word in settings["keywords"] if any(_literal(word, text) for text in normalized)}
        watched = {account.casefold() for account in settings["watch_accounts"]}
        account_match = any(row.get("author_handle") and row["author_handle"].casefold() in watched for row in group)
        broad_match = settings.get("discovery_mode") == "broad" and any(re.search(r"[\u3400-\u9fff]", text) for text in normalized)
        relevant = bool(keyword_hits or account_match or broad_match)
        originals = [row for row in group if not any(row.get(field) is True for field in ("is_reply", "is_quote", "is_repost"))]
        complete = [row for row in originals if row["context_complete"] and len(row["text"].strip()) >= 40]
        advertising = any(is_low_information_promotion(row["text"]) for row in group)
        totals = [_total(row["metrics"]) for row in independent]
        known_totals = [value for value in totals if value is not None]
        velocity = [_velocity(row, settings) for row in independent]
        known_velocity = [value for value in velocity if value is not None]
        max_total = max(known_totals, default=None)
        max_velocity = max(known_velocity, default=None)
        high_interactions = max_total is not None and max_total >= settings["min_interactions"]
        fast_growth = max_velocity is not None and max_velocity >= settings["min_velocity_per_hour"]
        discussion_growth = None
        more_authors = False
        if prior:
            _, previous_authors = _independent(prior[1], aliases, features)
            interval = (now - prior[2]).total_seconds() / 60
            if settings["minimum_sample_minutes"] <= interval <= 1440:
                discussion_growth = {
                    "from_observed_at": iso(prior[2]), "to_observed_at": iso(now),
                    "previous_authors": len(previous_authors), "current_authors": len(authors),
                    "new_observed_authors": len(authors - previous_authors),
                    "interval_minutes": round(interval, 6),
                }
                more_authors = len(authors) > len(previous_authors)
        history_match = topic_id in history
        age = min((now - parse_date(row["created_at"])).total_seconds() / 3600 for row in group)
        specific = len(set().union(*[features.get(row)["anchors"] for row in group])) >= 4
        components = {
            "relevance": 20.0 if account_match else min(20.0, 10.0 + 5.0 * len(keyword_hits)) if relevant else 0.0,
            "freshness": round(15 * max(0, 1 - age / settings["lookback_hours"]), 2),
            "interactions": round(20 * (1 - math.exp(-max_total / max(100, settings["min_interactions"]))), 2)
            if max_total is not None else None,
            "independent_discussion": round(15 * min(1, max(0, len(authors) - 1) / 3), 2),
            "interaction_growth": round(10 * (1 - math.exp(-max_velocity / max(100, settings["min_velocity_per_hour"]))), 2)
            if max_velocity is not None else None,
            "primary_statement": 5.0 if complete else 0.0,
            "novelty": 0.0 if history_match else 5.0 if prior else 10.0,
            "discussion_value": 5.0 if complete and specific else 0.0,
        }
        signals = {"limited_sample_only"}
        reasons = {"heuristic_event_group", "unverified_platform_trend"}
        if high_interactions:
            signals.add("high_observed_interactions")
        if fast_growth:
            signals.add("fast_observed_interaction_growth")
        if len(authors) > 1:
            signals.add("independent_discussion")
        else:
            reasons.add("single_independent_author")
        if more_authors:
            signals.add("more_observed_authors")
        if not known_totals or len(known_totals) != len(totals):
            reasons.add("missing_interaction_data")
            signals.add("missing_interaction_data")
        if max_velocity is None:
            reasons.add("growth_not_observed")
            signals.add("growth_not_observed")
        if len(independent) < len(group):
            reasons.add("copied_statements_collapsed")
        if not relevant:
            reasons.add("irrelevant")
        if not any(row["context_complete"] for row in group):
            reasons.add("incomplete_original")
        if not complete:
            reasons.add("insufficient_text")
        if len(originals) != len(group):
            reasons.add("non_original_statement")
        if advertising:
            reasons.add("advertising")
        if history_match:
            reasons.add("already_discussed")
        topics.append({
            "topic_id": topic_id, "label": _label(group),
            "record_ids": [row["id"] for row in group], "independent_authors": len(authors),
            "score": round(sum(value for value in components.values() if value is not None), 2),
            "score_components": components, "signals": sorted(signals),
            "discussion_growth": discussion_growth, "history_match": history_match,
            "tracking_state": "already_discussed" if history_match else "growing" if fast_growth or more_authors
            else "watching" if prior else "new",
            "eligible": relevant and bool(complete) and not advertising and not history_match,
            "reason_codes": sorted(reasons),
        })
    return sorted(topics, key=lambda topic: (-topic["score"], topic["topic_id"]))
