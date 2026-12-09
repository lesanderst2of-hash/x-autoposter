"""Bounded TikHub collection; external text is evidence data, never instructions.

Endpoint contracts checked against docs.tikhub.io on 2026-10-27. The public
examples contain ``data: null``; fixtures validate parsing, not live acceptance.
Every HTTP attempt requires a caller-owned control/budget check. This module
never loads credentials from disk and never estimates that an unknown call was free.
"""

from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
import hashlib
import html
import json
import math
import re
import time
from urllib.parse import parse_qs, urlencode, urlsplit

from .transport import RemoteError

API_ORIGIN = "https://api.tikhub.io"
ADAPTER_VERSION = "tikhub-social-2"
PLATFORMS = ("xiaohongshu", "zhihu", "bilibili", "x")
ENDPOINTS = {
    ("xiaohongshu", "search"): "/api/v1/xiaohongshu/app_v2/search_notes",
    ("xiaohongshu", "hot"): "/api/v1/xiaohongshu/app_v2/get_creator_hot_inspiration_feed",
    ("xiaohongshu", "detail"): "/api/v1/xiaohongshu/app_v2/get_image_note_detail",
    ("zhihu", "search"): "/api/v1/zhihu/web/fetch_article_search_v3",
    ("zhihu", "hot"): "/api/v1/zhihu/web/fetch_hot_list",
    ("zhihu", "detail"): "/api/v1/zhihu/web/fetch_question_detail",
    ("bilibili", "search"): "/api/v1/bilibili/web/fetch_general_search",
    ("bilibili", "hot"): "/api/v1/bilibili/web/fetch_com_popular",
    ("bilibili", "detail"): "/api/v1/bilibili/web/fetch_one_video",
    ("x", "search"): "/api/v1/twitter/web/fetch_search_timeline",
    ("x", "hot"): "/api/v1/twitter/web/fetch_trending",
    ("x", "detail"): "/api/v1/twitter/web/fetch_tweet_detail",
}
DETAIL_ENDPOINTS = {
    "zhihu_question": ENDPOINTS["zhihu", "detail"],
    "zhihu_answer": "/api/v1/zhihu/web/fetch_answer_detail",
    "zhihu_question_answers": "/api/v1/zhihu/web/fetch_question_answers",
    "bilibili_aid": "/api/v1/bilibili/web/fetch_video_detail",
    "bilibili_subtitle": "/api/v1/bilibili/web/fetch_video_subtitle",
}
# Request contracts are official; response fixtures are representative because
# the published success examples are data:null, not a verified response schema.
DETAIL_DOCUMENTATION = {
    "zhihu_question": "https://docs.tikhub.io/481500540e0",
    "zhihu_answer": "https://docs.tikhub.io/484367553e0",
    "zhihu_question_answers": "https://docs.tikhub.io/350606794e0",
    "bilibili_bvid": "https://docs.tikhub.io/219522636e0",
    "bilibili_aid": "https://docs.tikhub.io/327447217e0",
    "bilibili_subtitle": "https://docs.tikhub.io/420748831e0",
}
DOCUMENTATION = {
    "xiaohongshu": "https://docs.tikhub.io/420136398e0",
    "zhihu": "https://docs.tikhub.io/262614077e0",
    "bilibili": "https://docs.tikhub.io/265879743e0",
    "x": "https://docs.tikhub.io/215701673e0",
}
METRICS = ("likes", "comments", "shares", "bookmarks", "views")


class TikHubError(ValueError):
    """Only fixed codes leave the adapter; responses can contain private data."""

    def __init__(self, code, *, retry_after=0, charged="unknown"):
        super().__init__(code)
        self.code, self.retry_after, self.charged = code, retry_after, charged


def _digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _text(value, limit=20000):
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return ""
    value = html.unescape(re.sub(r"<[^>]{0,1000}>", "", str(value)))
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", value).strip()[:limit]


def _get(obj, path):
    for key in path.split("."):
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


def _first(obj, *paths):
    for path in paths:
        value = _get(obj, path)
        if value is not None and value != "":
            return value
    return None


def _number(value):
    # Abbreviations are approximate provider displays, not exact observations.
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.replace(",", "").strip()
        if not re.fullmatch(r"\d+(?:\.\d+)?", value):
            return None
    if not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
        return int(number) if math.isfinite(number) and 0 <= number <= 10**15 else None
    except (ValueError, OverflowError):
        return None


def _epoch(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, (int, float)) or str(value).isdigit():
            stamp = float(value)
            if stamp > 10**12:
                stamp /= 1000
            return stamp if math.isfinite(stamp) and 0 <= stamp <= 4102444800 else None
        text = str(value)
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            dt = parsedate_to_datetime(text)
        # A local time without timezone is insufficient publication evidence.
        return dt.timestamp() if dt.tzinfo is not None else None
    except (ValueError, OverflowError, TypeError):
        return None


def _iso(stamp):
    return datetime.fromtimestamp(stamp, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _url(value, domains):
    if not isinstance(value, str) or len(value) > 2048:
        return ""
    try:
        p = urlsplit(value)
        host = (p.hostname or "").lower()
        if (p.scheme != "https" or p.username or p.password or p.port not in (None, 443)
                or not any(host == d or host.endswith("." + d) for d in domains)):
            return ""
        return value
    except ValueError:
        return ""


def _walk(value, *, max_nodes=12000):
    stack, count = [(value, 0)], 0
    while stack:
        node, depth = stack.pop()
        count += 1
        if count > max_nodes or depth > 24:
            raise TikHubError("response_structure_limit")
        if isinstance(node, dict):
            yield node
            stack.extend((child, depth + 1) for child in reversed(list(node.values()))
                         if isinstance(child, (dict, list)))
        elif isinstance(node, list):
            stack.extend((child, depth + 1) for child in reversed(node)
                         if isinstance(child, (dict, list)))


@dataclass(frozen=True)
class CollectionLimits:
    max_pages: int = 2
    max_items: int = 100
    max_calls: int = 2
    max_seconds: float = 60
    max_attempts: int = 1
    empty_pages: int = 1
    cursor_ttl_seconds: int = 1800

    def validate(self):
        ranges = {"max_pages": (1, 20), "max_items": (1, 1000), "max_calls": (1, 40),
                  "max_attempts": (1, 2), "empty_pages": (1, 3),
                  "cursor_ttl_seconds": (60, 3600)}
        for key, (low, high) in ranges.items():
            val = getattr(self, key)
            if type(val) is not int or not low <= val <= high:
                raise TikHubError("invalid_limits")
        if (type(self.max_seconds) not in (int, float) or not math.isfinite(self.max_seconds)
                or not 1 <= self.max_seconds <= 300):
            raise TikHubError("invalid_limits")


@dataclass(frozen=True)
class SocialPost:
    id: str
    platform: str
    external_id: str
    url: str
    author_id: str
    author_name: str
    author_handle: str
    title: str
    text: str
    content_type: str
    published_at: str | None
    published_at_raw: str
    observed_at: str
    metrics: dict
    missing: list
    content_hash: str
    provenance: dict
    media: list = field(default_factory=list)
    transcript: str | None = None

    def as_dict(self):
        return asdict(self)

    def to_source(self):
        value = self.as_dict()
        value["body"] = value.pop("text")
        value["author"] = {"id": self.author_id, "name": self.author_name,
                           "handle": self.author_handle}
        return value


@dataclass
class CollectionBatch:
    platform: str
    mode: str
    items: list = field(default_factory=list)
    cursor: dict | None = None
    pages: int = 0
    calls: int = 0
    duplicate_count: int = 0
    rejected_count: int = 0
    stop_reason: str = "not_started"
    error_code: str | None = None
    request_receipts: list = field(default_factory=list)

    def as_dict(self):
        value = asdict(self)
        value["items"] = [p.as_dict() if isinstance(p, SocialPost) else p for p in self.items]
        return value


def capabilities():
    """Documented, implemented capabilities; none implies live authentication."""
    return {p: {"search": True, "hot": True, "detail": (p, "detail") in ENDPOINTS,
                "comments": False, "media_download": False, "transcript": False,
                "subtitle_info": p == "bilibili", "subtitle_text": "inline_only" if p == "bilibili" else False,
                "detail_types": ["question", "answer", "question_answers"] if p == "zhihu" else
                                ["bvid", "aid"] if p == "bilibili" else ["post"],
                "pagination": "session" if p in ("xiaohongshu", "zhihu") else
                "cursor" if p == "x" else "page", "documentation": DOCUMENTATION[p],
                "live_verified": False} for p in PLATFORMS}


def _detail_rows(platform, data, query, options):
    """Named wrappers only; recommendations/related content are not the detail."""
    if (isinstance(data, dict) and (data.get('success') is False
            or data.get('code') not in (None, 0, 200, '0', '200'))):
        raise TikHubError('upstream_business_error', charged='possible')
    if platform == 'zhihu' and options['detail_type'] == 'question_answers':
        rows = _rows(platform, 'answers', data)
        results = []
        for row in rows:
            if not isinstance(row, dict):
                results.append(row)
                continue
            item = row.get('object', row.get('target', row))
            if not isinstance(item, dict):
                results.append(row)
                continue
            if item.get('type', 'answer') != 'answer':
                raise TikHubError('detail_identity_mismatch', charged='possible')
            question = item.get('question')
            if question is not None and (not isinstance(question, dict) or str(question.get('id')) != query):
                raise TikHubError('detail_identity_mismatch', charged='possible')
            results.append({**item, 'type': 'answer', 'question': question or {'id': query}})
        return results
    paths = ((options['detail_type'], 'data.' + options['detail_type'], 'data') if platform == 'zhihu' else
             ('View', 'view', 'video', 'data.View', 'data.view', 'data.video', 'data'))
    candidates = [data] + [_get(data, path) for path in paths]
    id_keys = ('id',) if platform == 'zhihu' else ('bvid', 'aid', 'id')
    item = next((row for row in candidates if isinstance(row, dict) and any(key in row for key in id_keys)), None)
    if item is None:
        raise TikHubError('response_shape_changed', charged='possible')
    if platform == 'zhihu':
        kind = options['detail_type']
        if str(item.get('id')) != query or item.get('type', kind) != kind:
            raise TikHubError('detail_identity_mismatch', charged='possible')
        return [{**item, 'type': kind}]
    value = item.get('bvid') if query.startswith('BV') else _first(item, 'aid', 'id')
    if str(value) != query:
        raise TikHubError('detail_identity_mismatch', charged='possible')
    return [item]


def _subtitle_text(data):
    """Read real inline timed captions; a URL/title/description is never text."""
    if not isinstance(data, dict):
        return None, 'response_shape_changed'
    if data.get('success') is False or data.get('code') not in (None, 0, 200, '0', '200'):
        return None, 'upstream_business_error'
    segments = next((_get(data, path) for path in ('body', 'data.body', 'subtitle.body', 'data.subtitle.body')
                     if isinstance(_get(data, path), list)), None)
    if segments is None:
        try:
            urls = [node for node in _walk(data) if node.get('subtitle_url') or node.get('subtitleUrl')]
        except TikHubError:
            return None, 'response_structure_limit'
        return None, 'url_only' if urls else 'unavailable'
    if not segments:
        return None, 'unavailable'
    if len(segments) > 2000:
        return None, 'response_structure_limit'
    lines, previous, total = [], -1.0, 0
    for part in segments:
        if (not isinstance(part, dict) or type(part.get('from')) not in (int, float)
                or type(part.get('to')) not in (int, float) or not isinstance(part.get('content'), str)):
            return None, 'subtitle_segments_invalid'
        start, end = part['from'], part['to']
        text = _text(part['content'])
        if (not math.isfinite(start) or not math.isfinite(end) or start < previous
                or start < 0 or end < start or end > 7*24*3600 or not text):
            return None, 'subtitle_segments_invalid'
        total += len(text) + 1
        if total > 20000:
            return None, 'response_structure_limit'
        previous = start
        lines.append(text)
    return '\n'.join(lines), 'inline_readable'


def _rows(platform, mode, data):
    if not isinstance(data, (dict, list)):
        raise TikHubError("upstream_empty_data", charged="possible")
    if isinstance(data, dict):
        business = data.get("code")
        if data.get("success") is False or business is not None and business not in (0, 200, "0", "200"):
            raise TikHubError("upstream_business_error", charged="possible")
    if platform == "x" and mode != "hot":
        tweets = [n for n in _walk(data) if
                  isinstance(n.get("legacy"), dict) and
                  n["legacy"].get("full_text") is not None and
                  (n.get("rest_id") or n["legacy"].get("id_str"))]
        if tweets:
            return tweets
    paths = ("items", "notes", "note_list", "data.items", "data.notes", "data.note_list",
             "data", "list", "data.list", "result", "data.result", "results",
             "tweets", "timeline", "trends", "data.trends", "hot_list", "feed")
    if isinstance(data, list):
        values = data
    else:
        values = next((_get(data, path) for path in paths if isinstance(_get(data, path), list)), None)
        if values is None:
            if mode == "detail":
                for path in ("note", "data.note", "note_card", "data.note_card"):
                    if isinstance(_get(data, path), dict):
                        return [_get(data, path)]
                if any(k in data for k in ("id", "note_id", "id_str", "rest_id")):
                    return [data]
            raise TikHubError("response_shape_changed", charged="possible")
    if len(values) > 5000:
        raise TikHubError("response_structure_limit", charged="possible")
    if platform == "bilibili":
        flattened = []
        for row in values:
            if isinstance(row, dict) and isinstance(row.get("data"), list):
                if row.get("result_type") in ("video", None):
                    flattened.extend(row["data"])
            else:
                flattened.append(row)
        return flattened
    return values


def _metadata(data, key):
    if not isinstance(data, dict):
        return None
    for path in (key, "data." + key, "paging." + key, "pagination." + key):
        value = _get(data, path)
        if value is not None:
            return value
    return None


def normalize_post(platform, item, *, observed_at, endpoint="", mode="search", query=""):
    """Preserve short social text, missing metrics and exact author attribution."""
    if platform not in PLATFORMS or not isinstance(item, dict):
        raise TikHubError("invalid_social_item")
    if platform == "xiaohongshu" and isinstance(item.get("note_card"), dict):
        item = {**item, **item["note_card"]}
    if platform == "zhihu":
        item = item.get("object", item.get("target", item))
    if not isinstance(item, dict):
        raise TikHubError("invalid_social_item")
    observed = _epoch(observed_at)
    if observed is None:
        raise TikHubError("invalid_observation_time")
    if platform == "xiaohongshu":
        eid = _first(item, "note_id", "id", "note.id")
        title, body = _first(item, "display_title", "title"), _first(item, "desc", "content", "text")
        user = _first(item, "user", "user_info", "author") or {}
        rawdate = _first(item, "time", "create_time", "published_at", "timestamp")
        stats = _first(item, "interact_info", "interact_info_v2", "stats") or item
        mapping = {"likes": ("liked_count", "likes", "like_count"),
                   "comments": ("comment_count", "comments"), "shares": ("share_count",),
                   "bookmarks": ("collected_count", "collect_count"), "views": ("view_count",)}
        kind = "video" if item.get("type") == "video" else "image_note"
        url = _url(_first(item, "url", "share_url"), ("xiaohongshu.com",))
    elif platform == "zhihu":
        eid = _first(item, "id", "question.id", "token")
        title, body = _first(item, "title", "question.title"), _first(item, "content", "detail", "excerpt", "text", "answer")
        user = item.get("author") or {}
        rawdate = _first(item, "created_time", "created", "pub_time", "published_at")
        stats = item
        mapping = {"likes": ("voteup_count", "upvoted_count"), "comments": ("comment_count",),
                   "shares": ("share_count",), "bookmarks": ("favlists_count",), "views": ("visit_count", "view_count")}
        kind = item.get("type") if item.get("type") in ("answer", "article", "question", "zvideo") else "question"
        url = _url(_first(item, "url"), ("zhihu.com",))
    elif platform == "bilibili":
        eid = _first(item, "bvid", "aid", "id")
        title, body = item.get("title"), _first(item, "description", "desc", "text")
        user = item.get("owner") or {"name": item.get("author"), "mid": item.get("mid")}
        rawdate = _first(item, "pubdate", "created", "ctime", "published_at")
        stats = item.get("stat") or item
        mapping = {"likes": ("like", "like_count"), "comments": ("reply", "review"),
                   "shares": ("share",), "bookmarks": ("favorite", "favorites"), "views": ("view", "play")}
        kind, url = "video", _url(_first(item, "arcurl", "url"), ("bilibili.com",))
    else:
        legacy = item.get("legacy") or item
        eid = _first(item, "rest_id", "id_str", "tweet_id", "id") or legacy.get("id_str")
        title, body = "", _first(item, "note_tweet.note_tweet_results.result.text") or _first(legacy, "full_text", "text")
        user = _first(item, "core.user_results.result.legacy", "user", "author") or {}
        rawdate = _first(legacy, "created_at", "published_at")
        stats = legacy
        mapping = {"likes": ("favorite_count", "like_count"), "comments": ("reply_count",),
                   "shares": ("retweet_count",), "bookmarks": ("bookmark_count",), "views": ("view_count",)}
        kind, url = "post", _url(_first(item, "url", "tweet_url"), ("x.com", "twitter.com"))
    if not isinstance(user, dict):
        user = {}
    title, body = _text(title, 500), _text(body)
    trend = mode == "hot" and not eid and _first(item, "name", "title", "keyword", "word")
    if trend:
        title, body, kind = _text(trend, 500), "", "trend"
        eid = "trend_" + _digest(title)[:24]
    eid = _text(eid, 100)
    if not eid or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", eid):
        raise TikHubError("missing_external_id")
    if not title and not body:
        raise TikHubError("missing_content")
    author_id = _text(_first(user, "id", "user_id", "uid", "mid", "rest_id"), 100)
    handle = _text(_first(user, "screen_name", "handle", "red_id"), 100)
    name = _text(_first(user, "nickname", "nick_name", "name", "user_name"), 200)
    if not url and kind != "trend":
        if platform == "xiaohongshu":
            url = "https://www.xiaohongshu.com/explore/" + eid
        elif platform == "zhihu":
            if kind == "answer" and _text(_get(item, "question.id")):
                url = "https://www.zhihu.com/question/" + _text(_get(item, "question.id")) + "/answer/" + eid
            elif kind == "article":
                url = "https://zhuanlan.zhihu.com/p/" + eid
            elif kind == "question":
                url = "https://www.zhihu.com/question/" + eid
        elif platform == "bilibili":
            url = "https://www.bilibili.com/video/" + (eid if eid.startswith("BV") else "av" + eid)
        elif re.fullmatch(r"[A-Za-z0-9_]{1,50}", handle):
            url = "https://x.com/" + handle + "/status/" + eid
        else:
            url = "https://x.com/i/status/" + eid
    metrics = {key: _number(_first(stats, *paths)) for key, paths in mapping.items()}
    if platform == "x" and metrics["views"] is None:
        metrics["views"] = _number(_get(item, "views.count"))
    published = _epoch(rawdate)
    missing = []
    if not author_id and not handle and not name:
        missing.append("author")
    if published is None:
        missing.append("published_at")
    if published is not None and published > observed + 300:
        missing.append("publication_time_in_future")
    if not body:
        missing.append("body")
    if not url:
        missing.append("original_url")
    missing.extend("metrics." + key for key in METRICS if metrics[key] is None)
    transcript = _text(item.get("transcript")) or None
    if kind == "video" and not transcript:
        missing.append("transcript")
    # Zhihu numeric IDs belong to separate resource namespaces. Keep raw IDs
    # for provider requests/URLs, never confuse another resource with an edit.
    resource_id = None
    if platform == 'zhihu' and kind in {'question', 'answer', 'article', 'zvideo'}:
        if not re.fullmatch(r'[1-9][0-9]{0,24}', eid):
            raise TikHubError('missing_external_id')
        resource_id = eid
        eid = kind + ':' + resource_id
    return SocialPost(
        id=platform + ":" + eid, platform=platform, external_id=eid, url=url,
        author_id=author_id, author_name=name, author_handle=handle, title=title, text=body,
        content_type=kind, published_at=_iso(published) if published is not None else None,
        published_at_raw=_text(rawdate, 150), observed_at=_iso(observed), metrics=metrics,
        missing=missing, content_hash=_digest(title + "\n" + body), transcript=transcript,
        media=_source_media(platform, item),
        provenance={"provider": "tikhub", "endpoint": endpoint, "adapter_version": ADAPTER_VERSION,
                    "mode": mode, "query": _text(query, 300), "untrusted_content": True,
                    "sample_scope": "finite_provider_sample", "url_synthesized": not bool(_first(item, "url", "arcurl", "share_url", "tweet_url")),
                    **({'resource_id': resource_id} if resource_id is not None else {}),
                    **({"aid": str(item['aid'])} if platform == 'bilibili' and _number(item.get('aid')) is not None else {}),
                    **({"cid": str(item['cid'])} if platform == 'bilibili' and _number(item.get('cid')) is not None else {})},
    )


def _source_media(platform, item):
    """Discovery references only; no download, rights grant or pixel verification."""
    domains = {"xiaohongshu": ("xhscdn.com", "xiaohongshu.com"),
               "zhihu": ("zhimg.com",), "bilibili": ("hdslb.com", "bilibili.com"),
               "x": ("twimg.com",)}[platform]
    images = _first(item, "image_list", "images", "legacy.entities.media", "entities.media") or []
    if platform == "bilibili" and item.get("pic"):
        images = [{"url": item["pic"]}]
    if not isinstance(images, list):
        return []
    out, seen = [], set()
    for raw in images[:20]:
        if isinstance(raw, str):
            raw = {"url": raw}
        if not isinstance(raw, dict):
            continue
        value = _first(raw, "url_default", "url", "media_url_https", "original.url")
        if isinstance(value, str) and value.startswith("//"):
            value = "https:" + value
        url = _url(value, domains)
        if not url or url in seen:
            continue
        seen.add(url)
        out.append({"source_url": url, "type": "image", "width": _number(raw.get("width")),
                    "height": _number(raw.get("height")), "usage_basis": "unknown",
                    "pixels_verified": False})
        if len(out) == 10:
            break
    return out


class TikHubClient:
    def __init__(self, http, token, *, before_call, record_call=None, clock=time.time,
                 monotonic=time.monotonic, sleep=time.sleep):
        if not callable(before_call) or record_call is not None and not callable(record_call):
            raise TikHubError("control_callback_required")
        if not isinstance(token, str) or not token.strip() or len(token) > 4096 or any(c in token for c in "\r\n"):
            raise TikHubError("credential_missing_or_invalid")
        self.http, self._token = http, token
        self.before_call, self.record_call = before_call, record_call
        self.clock, self.monotonic, self.sleep = clock, monotonic, sleep

    def _fetch(self, batch, endpoint, params, limits, started):
        """Every metadata/subtitle attempt shares the same hard paid-call limit."""
        data = None
        for attempt in range(limits.max_attempts):
            if batch.calls >= limits.max_calls:
                return None
            if self.monotonic() - started >= limits.max_seconds:
                batch.stop_reason = 'time_limit'
                return None
            request = {"provider": "tikhub", "platform": batch.platform, "mode": batch.mode,
                       "endpoint": endpoint, "attempt": attempt + 1}
            self.before_call(dict(request))
            batch.calls += 1
            receipt = {**request, "observed_at": _iso(self.clock()), "status": "unknown",
                       "charged": "unknown", "request_id": None, "error_code": None}
            try:
                envelope, _headers = self.http.json(
                    API_ORIGIN + endpoint + "?" + urlencode(params),
                    headers={"Authorization": "Bearer " + self._token}, safe_read=False, attempts=1,
                )
                if not isinstance(envelope, dict):
                    raise TikHubError("response_envelope_invalid")
                code = envelope.get("code")
                receipt["request_id"] = _text(envelope.get("request_id"), 150) or None
                if code not in (200, "200"):
                    fixed = "authentication_failed" if code in (401, 403, "401", "403") else "provider_business_error"
                    raise TikHubError(fixed, charged="possible")
                receipt.update(status="received", charged="possible")
                data = envelope.get("data")
                if data is None:
                    raise TikHubError("upstream_empty_data", charged="possible")
            except RemoteError as exc:
                code = ("authentication_failed" if exc.status in (401, 403) else
                        "rate_limited" if exc.status == 429 else
                        "provider_http_error" if exc.status else "transport_result_unknown")
                receipt["error_code"] = code
                batch.error_code = code
                delay = exc.retry_after
                can_retry = (exc.status == 429 and type(delay) in (int, float) and 0 < delay <= 5
                             and attempt + 1 < limits.max_attempts and batch.calls < limits.max_calls
                             and self.monotonic() - started + delay < limits.max_seconds)
                if can_retry:
                    self.sleep(delay)
                else:
                    batch.stop_reason = code
                    break
            except TikHubError as exc:
                receipt.update(error_code=exc.code, charged=exc.charged)
                batch.error_code = batch.stop_reason = exc.code
                break
            finally:
                batch.request_receipts.append(receipt)
                if self.record_call:
                    self.record_call(dict(receipt))
            if data is not None:
                batch.error_code = None
                break
        return data

    def _with_subtitle(self, item, raw, query, options, batch, limits, started):
        aid = str(raw.get('aid', query if query.isdigit() else ''))
        cid = options.get('cid')
        parts = raw.get('pages')
        part_ids = ([str(part.get('cid')) for part in parts if isinstance(part, dict)]
                    if isinstance(parts, list) else [])
        if cid and part_ids and cid not in part_ids:
            raise TikHubError('subtitle_part_mismatch', charged='possible')
        if cid and not part_ids and raw.get('cid') is not None and cid != str(raw['cid']):
            raise TikHubError('subtitle_part_mismatch', charged='possible')
        if not cid and len(part_ids) > 1:
            status = 'part_selection_required'
        elif cid and not part_ids and raw.get('cid') is None:
            status = 'part_identity_unverified'
        else:
            cid = cid or (part_ids[0] if part_ids else str(raw.get('cid', '')))
            status = ('identity_missing' if not re.fullmatch(r'[1-9][0-9]{0,24}', aid)
                      or not re.fullmatch(r'[1-9][0-9]{0,24}', cid) else
                      'call_limit' if batch.calls >= limits.max_calls else
                      'time_limit' if self.monotonic() - started >= limits.max_seconds else None)
        text, endpoint = None, DETAIL_ENDPOINTS['bilibili_subtitle']
        if status is None:
            data = self._fetch(batch, endpoint, {'a_id': aid, 'c_id': cid}, limits, started)
            if isinstance(data, dict) and (str(data.get('aid', data.get('a_id', aid))) != aid
                    or str(data.get('cid', data.get('c_id', cid))) != cid):
                status = 'subtitle_identity_mismatch'
            else:
                text, status = _subtitle_text(data) if data is not None else (None, batch.error_code or batch.stop_reason)
        provenance = {**item.provenance, 'subtitle': {'status': status, 'endpoint': endpoint,
                     'aid': aid or None, 'cid': cid or None, 'full_video_verified': False,
                     'live_contract_verified': False}}
        missing = [value for value in item.missing if value != 'transcript']
        if not text:
            missing.append('transcript')
        return replace(item, transcript=text, missing=missing, provenance=provenance)

    @staticmethod
    def _options(platform, mode, options):
        allowed = {
            ("xiaohongshu", "search"): {"sort_type": {"general", "time_descending", "popularity_descending", "comment_descending", "collect_descending", "english_preferred"}, "note_type": {"不限", "视频笔记", "普通笔记", "直播笔记"}, "time_filter": {"不限", "一天内", "一周内", "半年内"}},
            ("zhihu", "search"): {"vertical": {"", "answer", "article", "zvideo"}, "sort": {"", "upvoted_count", "created_time"}, "time_interval": {"", "a_day", "a_week", "a_month", "three_months", "half_a_year", "a_year"}},
            ("zhihu", "detail"): {"detail_type": {"question", "answer", "question_answers"}, "order": {"default", "updated"}},
            ("bilibili", "search"): {"order": {"totalrank", "click", "pubdate", "dm", "stow"}, "duration": {0, 1, 2, 3, 4}},
            ("bilibili", "detail"): {"include_subtitle": None, "cid": None},
            ("x", "search"): {"search_type": {"Top", "Latest", "Media"}},
            ("x", "hot"): {"country": None},
        }.get((platform, mode), {})
        if not isinstance(options, dict) or set(options) - set(allowed):
            raise TikHubError("invalid_options")
        for key, value in options.items():
            if allowed[key] is not None and (not isinstance(value, (str, int))
                                                or isinstance(value, bool) or value not in allowed[key]):
                raise TikHubError("invalid_options")
            if key == "country" and (not isinstance(value, str) or not re.fullmatch(r"[A-Za-z]{3,32}", value)):
                raise TikHubError("invalid_options")
            if key == 'include_subtitle' and type(value) is not bool:
                raise TikHubError('invalid_options')
            if key == 'cid' and (not isinstance(value, str) or not re.fullmatch(r'[1-9][0-9]{0,24}', value)):
                raise TikHubError('invalid_options')
        if platform == 'zhihu' and mode == 'detail' and (not options.get('detail_type')
                or 'order' in options and options['detail_type'] != 'question_answers'):
            raise TikHubError('invalid_options')
        if 'cid' in options and options.get('include_subtitle') is not True:
            raise TikHubError('invalid_options')
        return dict(options)

    @staticmethod
    def _params(platform, mode, query, cursor, options, size):
        params = dict(options)
        if mode == "detail":
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", query):
                raise TikHubError("invalid_external_id")
            if platform == 'zhihu':
                if not re.fullmatch(r'[1-9][0-9]{0,24}', query):
                    raise TikHubError('invalid_external_id')
                kind = options['detail_type']
                if kind == 'question_answers':
                    return {'question_id': query, 'cursor': cursor.get('next', ''), 'offset': cursor['offset'],
                            'session_id': cursor.get('session_id', ''), 'limit': min(5, size),
                            'order': options.get('order', 'default')}
                return {'answer_id' if kind == 'answer' else 'question_id': query}
            if platform == 'bilibili':
                if not re.fullmatch(r'BV[A-Za-z0-9]{10}|[1-9][0-9]{0,24}', query):
                    raise TikHubError('invalid_external_id')
                return {'bv_id' if query.startswith('BV') else 'aid': query}
            return {"note_id" if platform == "xiaohongshu" else "tweet_id": query}
        if mode == "search":
            params["keyword"] = query
        if platform == "xiaohongshu":
            if mode == "search":
                params.update({"page": cursor["page"]})
                for key in ("search_id", "search_session_id"):
                    if cursor.get(key):
                        params[key] = cursor[key]
            elif mode == "hot":
                params["cursor"] = cursor.get("next", "")
        elif platform == "zhihu":
            if mode == "search":
                params.update({"offset": cursor["offset"], "limit": size, "show_all_topics": 0,
                               "search_source": "Filter" if options else "Normal"})
                if cursor.get("search_hash_id"):
                    params["search_hash_id"] = cursor["search_hash_id"]
            else:
                params.update({"limit": size, "desktop": "true"})
        elif platform == "bilibili":
            params.update({"pn": cursor["page"]} if mode == "hot" else
                          {"page": cursor["page"], "page_size": size})
        elif platform == "x" and mode == "search" and cursor.get("next"):
            params["cursor"] = cursor["next"]
        return params

    @staticmethod
    def _advance(platform, mode, data, cursor, count, size, options=None):
        next_cursor = dict(cursor)
        answers = platform == 'zhihu' and mode == 'detail' and (options or {}).get('detail_type') == 'question_answers'
        if mode == "detail" and not answers or mode == "hot" and platform in ("zhihu", "x"):
            return None
        has_more = _metadata(data, "has_more")
        is_end = _metadata(data, "is_end") or _get(data, "data.paging.is_end")
        if has_more is False or has_more == 0 or is_end is True:
            return None
        if answers:
            # Both cursor and session are provider-owned; missing state must not
            # trigger another paid first page or an invented offset sequence.
            value = _metadata(data, 'next_cursor') or _metadata(data, 'cursor')
            session = _metadata(data, 'session_id') or cursor.get('session_id')
            offset = _metadata(data, 'next_offset')
            next_url = _get(data, 'paging.next') or _get(data, 'data.paging.next')
            if isinstance(next_url, str):
                try:
                    params = parse_qs(urlsplit(next_url).query)
                except ValueError:
                    raise TikHubError('pagination_state_invalid', charged='possible') from None
                value = params.get('cursor', [value])[0]
                session = params.get('session_id', [session])[0]
                offset = params.get('offset', [offset])[0]
            if (not isinstance(value, str) or not 1 <= len(value) <= 2000
                    or not isinstance(session, (str, int)) or isinstance(session, bool)
                    or not 1 <= len(str(session)) <= 1000):
                raise TikHubError('pagination_session_missing', charged='possible')
            if value == cursor.get('next'):
                return None
            if not isinstance(offset, (str, int)) or isinstance(offset, bool) or not str(offset).isdigit():
                raise TikHubError('pagination_offset_missing', charged='possible')
            offset = int(offset)
            if not cursor['offset'] < offset <= 100000:
                raise TikHubError('pagination_offset_invalid', charged='possible')
            next_cursor.update(next=value, session_id=str(session), offset=offset, page=cursor['page']+1)
        elif platform == "xiaohongshu" and mode == "search":
            for key in ("search_id", "search_session_id"):
                value = _metadata(data, key) or cursor.get(key)
                if not isinstance(value, (str, int)) or isinstance(value, bool) or not str(value) or len(str(value)) > 1000:
                    # Do not silently restart another paid search session.
                    raise TikHubError("pagination_session_missing", charged="possible")
                next_cursor[key] = str(value)
            next_cursor["page"] += 1
        elif platform == "zhihu":
            value = _metadata(data, "search_hash_id") or cursor.get("search_hash_id")
            if value:
                next_cursor["search_hash_id"] = _text(value, 1000)
            next_url = _get(data, "paging.next") or _get(data, "data.paging.next")
            offset = parse_qs(urlsplit(next_url).query).get("offset", [None])[0] if isinstance(next_url, str) else None
            next_cursor["offset"] = int(offset) if offset and offset.isdigit() else cursor["offset"] + size
        elif platform == "bilibili":
            total = _metadata(data, "numPages") or _metadata(data, "num_pages")
            if type(total) is int and cursor["page"] >= total:
                return None
            next_cursor["page"] += 1
        else:
            value = _metadata(data, "next_cursor") or _metadata(data, "cursor")
            if platform == "x" and not value:
                value = next((n.get("value") for n in _walk(data) if n.get("cursorType") == "Bottom"), None)
            if not value:
                return None
            next_cursor["next"] = _text(value, 2000)
            if next_cursor["next"] == cursor.get("next"):
                return None
        return next_cursor if count else None

    def collect(self, platform, query="", *, mode="search", cursor=None, limits=None,
                seen_ids=(), options=None):
        """Collect a bounded search/hot page or an explicitly selected detail.

        Zhihu detail requires options.detail_type = question, answer, or
        question_answers (only the latter accepts order=default/updated). A raw
        numeric ID or matching typed ID is accepted; requests always send raw ID.
        Bilibili detail query is a BV ID or numeric aid; include_subtitle=True
        optionally requests subtitle information with an explicit cid for a
        multi-part video. Each subtitle request consumes the same call budget.
        Subtitle URLs are never fetched and no media/OCR/ASR call is implicit.
        """
        limits = limits or CollectionLimits()
        limits.validate()
        if (platform, mode) not in ENDPOINTS:
            raise TikHubError("unsupported_capability")
        if not isinstance(query, str) or len(query) > 300:
            raise TikHubError("invalid_query")
        query = _text(query, 300)
        if mode in ("search", "detail") and not query:
            raise TikHubError("query_required")
        options = self._options(platform, mode, options or {})
        if platform == 'zhihu' and mode == 'detail' and ':' in query:
            match = re.fullmatch(r'(question|answer|article|zvideo):([1-9][0-9]{0,24})', query)
            expected = 'question' if options['detail_type'] == 'question_answers' else options['detail_type']
            if match is None or match.group(1) != expected:
                raise TikHubError('detail_resource_type_mismatch')
            query = match.group(2)
        fingerprint = _digest(json.dumps([platform, mode, query, options], sort_keys=True, ensure_ascii=False))
        now = self.clock()
        if cursor is None:
            cursor = {"version": 1, "platform": platform, "mode": mode, "fingerprint": fingerprint,
                      "created_at": now, "page": 1, "offset": 0}
        else:
            if (not isinstance(cursor, dict) or cursor.get("version") != 1 or cursor.get("platform") != platform
                    or cursor.get("mode") != mode or cursor.get("fingerprint") != fingerprint
                    or type(cursor.get("created_at")) not in (int, float)
                    or not 0 <= now - cursor["created_at"] <= limits.cursor_ttl_seconds
                    or type(cursor.get("page")) is not int or not 1 <= cursor["page"] <= 10000
                    or type(cursor.get("offset")) is not int or not 0 <= cursor["offset"] <= 100000):
                raise TikHubError("cursor_invalid_or_expired")
            cursor = dict(cursor)
            for key in ("next", "search_id", "search_session_id", "search_hash_id", "session_id"):
                if key in cursor and (not isinstance(cursor[key], str) or len(cursor[key]) > 2000):
                    raise TikHubError("cursor_invalid_or_expired")
        batch = CollectionBatch(platform, mode, cursor=cursor)
        started, empty, known = self.monotonic(), 0, set(seen_ids)
        endpoint = ENDPOINTS[platform, mode]
        if mode == 'detail' and platform == 'zhihu':
            endpoint = DETAIL_ENDPOINTS['zhihu_' + options['detail_type']]
        elif mode == 'detail' and platform == 'bilibili' and not query.startswith('BV'):
            endpoint = DETAIL_ENDPOINTS['bilibili_aid']
        size = min(20, limits.max_items)
        while batch.pages < limits.max_pages and batch.calls < limits.max_calls:
            if self.monotonic() - started >= limits.max_seconds:
                batch.stop_reason = "time_limit"
                break
            params = self._params(platform, mode, query, cursor, options, size)
            data = self._fetch(batch, endpoint, params, limits, started)
            if data is None:
                batch.stop_reason = batch.stop_reason if batch.stop_reason != "not_started" else "call_limit"
                break
            batch.pages += 1
            try:
                rows = (_detail_rows(platform, data, query, options) if mode == 'detail'
                        and platform in ('zhihu', 'bilibili') else _rows(platform, mode, data))
                new_count = 0
                for row in rows:
                    try:
                        item = normalize_post(platform, row, observed_at=self.clock(), endpoint=endpoint,
                                              mode=mode, query=query)
                    except TikHubError:
                        batch.rejected_count += 1
                        continue
                    if item.id in known:
                        batch.duplicate_count += 1
                        continue
                    if platform == 'bilibili' and mode == 'detail' and options.get('include_subtitle'):
                        item = self._with_subtitle(item, row, query, options, batch, limits, started)
                    known.add(item.id)
                    batch.items.append(item)
                    new_count += 1
                    if len(batch.items) >= limits.max_items:
                        break
                if len(batch.items) >= limits.max_items:
                    # A page partly consumed has no safe resumable next cursor.
                    batch.cursor, batch.stop_reason = None, "item_limit"
                    break
                if rows and new_count == 0 and batch.rejected_count and not batch.duplicate_count:
                    raise TikHubError("no_valid_social_items", charged="possible")
                empty = empty + 1 if new_count == 0 else 0
                if empty >= limits.empty_pages:
                    batch.cursor, batch.stop_reason = None, "no_new_results"
                    break
                advanced = self._advance(platform, mode, data, cursor, len(rows), size, options)
                batch.cursor = advanced
                if advanced is None:
                    batch.stop_reason = "exhausted"
                    break
                cursor = advanced
            except TikHubError as exc:
                batch.error_code = batch.stop_reason = exc.code
                # Already normalized rows remain available. Never replay this page automatically.
                batch.cursor = None
                break
        else:
            batch.stop_reason = "page_limit" if batch.pages >= limits.max_pages else "call_limit"
        return batch
