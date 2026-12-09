"""Official read-only adapters. No cookies, browser automation or write endpoints.

Buffer reuses the publisher's atomic API ledger and cooldown. Official X reads
require a separate explicit allowance and the same global ledger. No retries.
"""

from dataclasses import dataclass
from datetime import timedelta
import math
import re
from urllib.parse import urlsplit

from .ai import BudgetExceeded
from .analytics import AnalyticsError, dated, digest, identifier, metric_values, source_metadata, x_id_from_url
from .publication import matches_publication
from .transport import RemoteError
from .util import iso

BUFFER_QUERY = """query AnalyticsPost($input: PostInput!) {
  post(input: $input) { id text channelId status externalLink sentAt metricsUpdatedAt
    metrics { type value unit }
    metadata { __typename ... on TwitterPostMetadata { retweet { id url } } } }
}"""
# This is an X-only mapping. Buffer's follows/saves/quotes enums are documented
# for other networks; do not infer that they are supported on the connected X.
BUFFER_METRICS = {
    "reactions": "likes",
    "comments": "replies",
    "reposts": "reposts",
    "impressions": "impressions",
}
X_METRICS = {
    "impression_count": "impressions",
    "like_count": "likes",
    "reply_count": "replies",
    "retweet_count": "reposts",
    "quote_count": "quotes",
    "bookmark_count": "bookmarks",
}

# X's documented v2 entities carry both the exact t.co token in text and its
# expanded URL. Only this same-response evidence can reverse serialization;
# redirects, display_url, media suffix deletion and fuzzy text are never used.
_SHORT_URL = re.compile(r"(?<![A-Za-z0-9_/:])https://t\.co/[A-Za-z0-9]+(?![A-Za-z0-9_/?#%=&.\-])")


def _x_text_matches(raw, expected_hash):
    """Match exact publication text, allowing evidence-backed URL expansion.

    A supplied note_tweet is authoritative complete text: its short top-level
    preview cannot validate a different or truncated registered body.
    """
    source = raw
    if raw.get("note_tweet") is not None:
        source = raw["note_tweet"]
        if not isinstance(source, dict):
            return False
    text = source.get("text")
    if not isinstance(text, str) or not text or len(text) > 30000:
        return False
    entities = source.get("entities", {})
    if not isinstance(entities, dict):
        return False
    urls = entities.get("urls", [])
    if not isinstance(urls, list) or len(urls) > 100:
        return False
    mapping = {}
    for row in urls:
        if not isinstance(row, dict):
            return False
        token, expanded = row.get("url"), row.get("expanded_url")
        if (
            not isinstance(token, str)
            or re.fullmatch(r"https://t\.co/[A-Za-z0-9]+", token) is None
            or not isinstance(expanded, str)
            or not expanded
            or len(expanded) > 4096
            or re.search(r"[\s\x00-\x1f\x7f]", expanded)
        ):
            return False
        try:
            u = urlsplit(expanded)
            if u.scheme not in ("https", "http") or not u.hostname or u.username or u.password:
                return False
        except ValueError:
            return False
        if token in mapping and mapping[token] != expanded:
            return False
        mapping[token] = expanded
    expanded_text = _SHORT_URL.sub(lambda m: mapping.get(m[0], m[0]), text)
    # Keep newlines, punctuation, media URLs and all other characters exact.
    return expected_hash in (digest(text), digest(expanded_text))


@dataclass(frozen=True)
class Options:
    enabled: bool = False
    approval_ref: str = ""
    provider: str = "buffer"
    daily_calls: int = 0
    daily_reserved_usd: float = 0
    per_call_reserved_usd: float = 0
    max_posts_per_run: int = 1
    buffer_headroom: int = 10

    def validate(self):
        if (
            type(self.enabled) is not bool
            or self.provider not in ("buffer", "x_official")
            or type(self.daily_calls) is not int
            or not 0 <= self.daily_calls <= 100
            or type(self.max_posts_per_run) is not int
            or not 1 <= self.max_posts_per_run <= 20
            or type(self.buffer_headroom) is not int
            or not 10 <= self.buffer_headroom <= 90
            or any(
                type(v) not in (int, float) or not math.isfinite(v) or not 0 <= v <= 10
                for v in (self.daily_reserved_usd, self.per_call_reserved_usd)
            )
        ):
            raise AnalyticsError("invalid_analytics_options")
        if self.enabled and (not self.approval_ref or len(self.approval_ref) > 128):
            raise AnalyticsError("specific_sync_approval_required")
        if self.provider == "x_official" and self.enabled and self.per_call_reserved_usd <= 0:
            raise AnalyticsError("paid_x_allowance_required")
        return self


class PublishingHeadroomLedger:
    """Apply publishing headroom inside the original atomic reservation."""

    def __init__(self, base, headroom):
        self.base, self.headroom = base, headroom

    def __getattr__(self, name):
        return getattr(self.base, name)

    def guarded_reserve(self, provider, stage, model, cost, now, limits):
        if provider != "buffer" or stage != "query" or cost != 0:
            raise AnalyticsError("analytics_read_only_required")
        tighter = [
            (since, max(0, cap - self.headroom), kind) if kind == "calls" else (since, cap, kind)
            for since, cap, kind in limits
        ]
        return self.base.guarded_reserve(provider, stage, model, cost, now, tighter)


class BufferInsights:
    name = "buffer"

    def __init__(self, buffer, *, personal_insights_approved=False, headroom=10):
        self.buffer = buffer
        self.approved = personal_insights_approved
        self.headroom = headroom

    def fetch(self, post, now):
        if self.approved is not True or not post["buffer_id"]:
            raise AnalyticsError("buffer_insights_permission_not_approved")
        b = self.buffer
        now = dated(now)
        if b.db.cooldown("buffer", now):
            raise BudgetExceeded("existing_buffer_cooldown")
        # Leave explicit room for existing publication/reconciliation. Atomic
        # reservation below still enforces all original provider limits.
        for delta, key, default in (
            (timedelta(days=1), "daily_request_budget", 90),
            (timedelta(days=30), "monthly_request_budget", 2500),
            (timedelta(minutes=15), "quarter_hour_request_budget", 90),
        ):
            if (
                b.db.api_total("buffer", now - delta)["calls"]
                >= b.cfg["buffer"].get(key, default) - self.headroom
            ):
                raise BudgetExceeded("analytics_preserves_publishing_headroom")
        base = b.db
        b.db = PublishingHeadroomLedger(base, self.headroom)
        try:
            data = b.query(BUFFER_QUERY, {"input": {"id": post["buffer_id"]}}, now)
        except BudgetExceeded:
            if base.cooldown("buffer", now):
                raise RemoteError("analytics_read_rate_limited", 429) from None
            raise
        finally:
            b.db = base
        raw = data.get("post")
        presentation = source_metadata(post.get("sources_json"))
        remote_published = dated(raw.get("sentAt")) if isinstance(raw, dict) else None
        stored_published = dated(post["published_at"])
        if (
            not isinstance(raw, dict)
            or raw.get("id") != post["buffer_id"]
            or raw.get("channelId") != b.channel
            or raw.get("status") != "sent"
            or digest(raw.get("text", "")) != post["text_hash"]
            or post["x_id"] is not None
            and x_id_from_url(raw.get("externalLink")) != post["x_id"]
            # Local publishing receipts use canonical UTC seconds. Buffer's
            # subsecond sentAt must match that second, with future checks kept
            # at full precision and no minute-level tolerance.
            or remote_published > now or stored_published > now
            or iso(remote_published) != iso(stored_published)
        ):
            raise AnalyticsError("buffer_publication_identity_mismatch")
        if presentation["publication_form"] != "unknown" and not matches_publication(
                raw, {"text": post["text"], "quote_id": presentation["quote_id"]}):
            raise AnalyticsError("buffer_publication_identity_mismatch")
        remote_id = x_id_from_url(raw.get("externalLink"))
        source_ids = {x_id_from_url(url) for url in presentation["source_urls"]
                      if re.fullmatch(r"https://(?:www\.)?(?:x|twitter)\.com/[^?#]+/status/[0-9]+/?", url)}
        if remote_id == presentation["quote_id"] or remote_id in source_ids:
            raise AnalyticsError("quoted_source_is_not_own_post")
        rows = raw.get("metrics")
        if rows is None or rows == [] or raw.get("metricsUpdatedAt") is None:
            return {"x_id": remote_id, "metrics": None}
        if not isinstance(rows, list) or len(rows) > 40:
            raise AnalyticsError("invalid_buffer_metrics")
        mapped = {}
        for r in rows:
            if not isinstance(r, dict):
                raise AnalyticsError("invalid_buffer_metrics")
            if r.get("type") not in BUFFER_METRICS:
                continue
            key = BUFFER_METRICS[r["type"]]
            value = r.get("value")
            if (
                key in mapped
                or r.get("unit") != "count"
                or type(value) not in (int, float)
                or not math.isfinite(value)
                or value != int(value)
            ):
                raise AnalyticsError("invalid_buffer_metrics")
            mapped[key] = int(value)
        if not mapped:
            return {"x_id": remote_id, "metrics": None}
        return {
            "source_updated_at": raw["metricsUpdatedAt"],
            "metrics": metric_values(mapped),
            "x_id": remote_id,
        }


class XOfficial:
    name = "x_official"

    def __init__(
        self,
        token,
        http,
        ledger,
        *,
        account_id,
        approved=False,
        private_metrics_approved=False,
        per_call_reserved_usd=0,
        daily_calls=0,
        daily_reserved_usd=0,
    ):
        self.token, self.http, self.ledger = token, http, ledger
        self.account = identifier(account_id)
        self.approved = approved
        self.private = private_metrics_approved
        self.cost, self.calls, self.daily = per_call_reserved_usd, daily_calls, daily_reserved_usd

    def fetch(self, post, now):
        identifier(post["x_id"])
        now = dated(now)
        if (
            self.approved is not True
            or post["account_id"] != self.account
            or not isinstance(self.token, str)
            or not self.token
            or any(c.isspace() for c in self.token)
            or self.cost < 0.005
            or self.calls <= 0
            or self.daily < self.cost
        ):
            raise AnalyticsError("official_x_permission_and_budget_required")
        if self.ledger.cooldown("x_metrics", now):
            raise BudgetExceeded("x_metrics_cooldown")
        if self.private and now - dated(post["published_at"]) > timedelta(days=30):
            raise AnalyticsError("private_metrics_30_day_limit")
        day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        self.ledger.guarded_reserve(
            "x_metrics",
            "analytics_read",
            "",
            self.cost,
            now,
            [(day, self.calls, "calls"), (day, self.daily, "cost")],
        )
        fields = "author_id,created_at,public_metrics,entities,note_tweet"
        # OAuth user context and own-post scope must be approved separately.
        if self.private:
            if now - dated(post["published_at"]) > timedelta(days=30):
                raise AnalyticsError("private_metrics_30_day_limit")
            fields += ",non_public_metrics"
        try:
            raw, _ = self.http.json(
                "https://api.x.com/2/tweets/" + post["x_id"] + "?tweet.fields=" + fields,
                headers={"Authorization": "Bearer " + self.token},
                safe_read=False,
            )
        except RemoteError as error:
            if error.status == 429:
                self.ledger.defer("x_metrics", now, error.retry_after or 3600)
            raise
        p = raw.get("data") if isinstance(raw, dict) else None
        if (
            not isinstance(p, dict)
            or p.get("id") != post["x_id"]
            or p.get("author_id") != self.account
            or dated(p.get("created_at")) != dated(post["published_at"])
            or not _x_text_matches(p, post["text_hash"])
            or raw.get("errors")
        ):
            raise AnalyticsError("official_x_identity_mismatch")
        public = p.get("public_metrics")
        if not isinstance(public, dict):
            raise AnalyticsError("official_x_metrics_missing")
        values = {target: public.get(source) for source, target in X_METRICS.items()}
        if self.private:
            private = p.get("non_public_metrics")
            if isinstance(private, dict):
                values["profile_clicks"] = private.get("user_profile_clicks")
        # Profile clicks != account profile visits; no post-level follow claim.
        return {"source_updated_at": now, "metrics": metric_values(values), "x_id": post["x_id"]}


def sync(store, account_id, provider, options, now):
    options.validate()
    now = dated(now)
    if not options.enabled or options.daily_calls == 0 or provider.name != options.provider:
        raise AnalyticsError("analytics_sync_disabled")
    if provider.name == "x_official" and (
        options.per_call_reserved_usd < provider.cost
        or options.daily_calls > provider.calls
        or options.daily_reserved_usd > provider.daily
    ):
        raise AnalyticsError("official_x_reservation_mismatch")
    plan = store.plan(account_id, provider.name, now)
    if plan["stopped"]:
        raise AnalyticsError("provider_stopped_reconciliation_required")
    result = {
        "attempted": 0,
        "completed": 0,
        "missing_metrics": 0,
        "stopped": None,
        "publications": 0,
    }
    # Plan has excluded same-day attempts. Recheck each reservation atomically;
    # a completed concurrent window does not consume this run's request limit.
    for row in plan["due"]:
        if result["attempted"] >= options.max_posts_per_run:
            break
        try:
            op = store.reserve_checkpoint(
                row,
                now,
                max_calls=options.daily_calls,
                max_reserved_usd=options.daily_reserved_usd,
                call_reserve_usd=options.per_call_reserved_usd,
            )
        except AnalyticsError as error:
            if str(error) in {"already_attempted_this_utc_day", "checkpoint_not_due"}:
                continue
            result["stopped"] = str(error)
            break
        result["attempted"] += 1
        try:
            data = provider.fetch(store.post(row["post_id"]), now)
            if data is not None and provider.name == "buffer":
                store.bind_identity(row["post_id"], account_id, data["x_id"], "buffer_receipt")
            if data is not None and data.get("metrics") is not None:
                store.snapshot(
                    row["post_id"],
                    provider.name,
                    now,
                    data["source_updated_at"],
                    data["metrics"],
                    x_id=data["x_id"],
                )
                result["completed"] += 1
            else:
                result["missing_metrics"] += 1
            store.finish(op, "success", now)
        except BudgetExceeded:
            store.finish(op, "budget_blocked", now, error="existing_budget_or_cooldown")
            result["stopped"] = "existing_budget_or_cooldown"
            break
        except RemoteError as error:
            state = {401: "auth_failed", 403: "permission_denied", 429: "rate_limited"}.get(
                error.status, "unknown"
            )
            store.finish(op, state, now, error=state)
            result["stopped"] = state
            break
        except AnalyticsError:
            store.finish(op, "invalid_response", now, error="identity_or_metrics_invalid")
            result["stopped"] = "identity_or_metrics_invalid"
            break
        except Exception:
            store.finish(op, "unknown", now, error="request_result_unknown")
            result["stopped"] = "request_result_unknown"
            break
    return result
