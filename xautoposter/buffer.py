"""Buffer's official GraphQL API. createPost has no documented idempotency key.

Immediate publication uses ShareMode shareNow, documented for createPost and as
an EditPostInput mode:
https://developers.buffer.com/guides/rest-migration.html
https://developers.buffer.com/types/EditPostInput.html
A shareNow readback is accepted only when dueAt/sentAt is within three minutes
of the request. A later time is not treated as success and is not retried.
"""

import json
import re
from datetime import timedelta

from .ai import BudgetExceeded
from .central_runtime import require_new_submission
from .media import (media_fingerprint, normalize_media, select_post_media,
                    validate_attachment_intent)
from .publication import matches_publication, publication_for
from .transport import RemoteError
from .util import iso, weighted_length


class AmbiguousDelivery(Exception):
    safe_message = "Buffer submission outcome unknown; reconciliation required"


class QueueFull(Exception):
    safe_message = "Buffer queue or daily posting limit reached"


class DefinitiveRejection(Exception):
    safe_message = "Buffer rejected submission; operator check required"


class AttachmentUnavailable(DefinitiveRejection):
    """Local rights/metadata no longer match; no remote create was attempted."""

    safe_message = "Approved attachment unavailable or authorization changed; review required"


class PlatformLengthRejected(DefinitiveRejection):
    """A local platform gate prevented submission; the full draft remains unchanged."""

    def __init__(self, length, limit, *, eligibility_unknown=False):
        self.length, self.limit = length, limit
        self.eligibility_unknown = eligibility_unknown
        if eligibility_unknown:
            self.safe_message = (
                "X long-post eligibility could not be verified from Buffer; "
                "full draft retained without submission"
            )
        else:
            self.safe_message = (
                f"X platform limit is {limit} weighted characters; "
                f"draft has {length}; full draft retained without submission"
            )
        super().__init__(self.safe_message)


FIELDS = (
    "id text channelId status dueAt createdAt sentAt externalLink "
    "metadata { __typename ... on TwitterPostMetadata { retweet { id url } } }"
)
# Documented ShareMode.shareNow is immediate. Anything further away is not this action.
IMMEDIATE_SECONDS = 180
LIST = (
    """query($input: PostsInput!, $after: String, $first: Int!) {
  posts(input:$input, after:$after, first:$first) {
    edges { node { %s } } pageInfo { hasNextPage endCursor }
  }
}"""
    % FIELDS
)
CREATE = (
    """mutation($input: CreatePostInput!) {
  createPost(input:$input) {
    __typename
    ... on PostActionSuccess { post { %s } }
    ... on MutationError { message }
  }
}"""
    % FIELDS
)


def immediate_delay_seconds(remote, now):
    """Seconds until Buffer will send this shareNow post, or None if it is not immediate.

    ``shareMode`` is checked only when the response includes it. The create
    selection used by ordinary scheduling does not ask for that field, so a
    missing value is not proof of a different mode. The time window is.
    """
    if not isinstance(remote, dict) or remote.get("status") not in ("scheduled", "sending", "sent"):
        return None
    share = remote.get("shareMode")
    if share not in (None, "shareNow"):
        return None
    from .util import parse_date

    sent = parse_date(remote.get("sentAt")) if remote.get("sentAt") else None
    due = parse_date(remote.get("dueAt")) if remote.get("dueAt") else None
    anchor = sent if remote.get("status") == "sent" else (due or sent)
    if remote.get("status") == "sent" and sent is None:
        return None
    if anchor is None:
        return 0 if remote.get("status") == "sending" else None
    delta = (anchor - now).total_seconds()
    if abs(delta) > IMMEDIATE_SECONDS:
        return None
    return max(0, int(delta))


def media_input_rejected(result):
    """Only a typed input rejection proves a bad attachment created no post."""
    return bool(isinstance(result, dict)
                and result.get("__typename") == "InvalidInputError"
                and isinstance(result.get("message"), str)
                and re.search(r"\b(?:assets?|media|images?|videos?|gifs?|photos?|thumbnails?)\b",
                              result["message"], re.I))


class Buffer:
    def __init__(self, key, organization, channel, http, db, cfg, clock=None,
                 media_fallback_guard=None):
        self.key, self.organization, self.channel = key, organization, channel
        self.http, self.db, self.cfg = http, db, cfg
        self.clock = clock
        self.central_submission_context = None
        # Manual single-post flows use their own approved-request guard; their
        # private cost ledger's automation pause flag is not publication authority.
        self.media_fallback_guard = media_fallback_guard
        # Eligibility comes only from a checked, live Buffer channel response.
        # A settings value or a previously saved diagnostic is not proof of a subscription.
        self._x_character_limit = None
        self._x_subscription_verified = False
        self._x_account_id = None

    def query(self, query, variables, now, *, mutation=False):
        now = self.clock() if self.clock else now
        if mutation:
            mutations = re.findall(r'\b(createPost|editPost|deletePost)\s*\(', query)
            action = {'createPost':'publish_inventory','editPost':'edit_remote','deletePost':'cancel_remote'}.get(
                mutations[0] if len(mutations) == 1 else None, 'unrecognized')
            raw_input = variables.get('input')
            # shareNow is the explicit one-post command, not a normal inventory slot
            # and not a customScheduled reschedule.
            if (isinstance(raw_input, dict) and raw_input.get('mode') == 'shareNow'
                    and action in ('publish_inventory', 'edit_remote')):
                action = 'publish_now'
            if getattr(self, 'central_mutation_kind', None) == 'publish_studio' and action in ('publish_now', 'publish_inventory'):
                action = 'publish_studio'
            require_new_submission(self.db, now, submission_context=self.central_submission_context, mutation_kind=action, mutation_input=raw_input if isinstance(raw_input, dict) else None)
        if self.db.cooldown("buffer", now):
            raise BudgetExceeded()
        b = self.cfg["buffer"]
        self.db.guarded_reserve(
            "buffer",
            "mutation" if mutation else "query",
            "",
            0,
            now,
            [
                (now - timedelta(days=30), b["monthly_request_budget"], "calls"),
                (now - timedelta(days=1), b.get("daily_request_budget", 90), "calls"),
                (now - timedelta(minutes=15), b.get("quarter_hour_request_budget", 90), "calls"),
            ],
        )
        if mutation and action == 'publish_studio':
            from .studio_publishing import mark_transport_start
            # A durable one-shot marker is written after local budget checks,
            # immediately before transport. Unknown writes can never be deferred.
            now = self.clock() if self.clock else now
            require_new_submission(self.db, now, submission_context=self.central_submission_context,
                                   mutation_kind=action, mutation_input=raw_input)
            mark_transport_start(self.db, self.central_submission_context, now)
        try:
            data, headers = self.http.json(
                "https://api.buffer.com",
                payload={"query": query, "variables": variables},
                headers={"Authorization": "Bearer " + self.key},
                safe_read=False,
            )
        except RemoteError as ex:
            if ex.status == 429:
                self.db.defer("buffer", now, ex.retry_after or 3600)
                raise BudgetExceeded() from None
            if mutation and ex.status not in (400, 401, 403, 404):
                raise AmbiguousDelivery() from None
            if mutation:
                raise DefinitiveRejection() from None
            raise
        # Honor all rolling windows from repeated/combined RateLimit headers.
        raw_limits = (
            headers.get_all("RateLimit", [])
            if hasattr(headers, "get_all")
            else [headers.get("RateLimit", "")]
        )
        for raw in raw_limits:
            for remaining, reset in re.findall(r"r\s*=\s*(\d+)\s*;\s*t\s*=\s*(\d+)", raw):
                if int(remaining) <= 2:
                    self.db.defer("buffer", now, int(reset))
        if data.get("errors"):
            # GraphQL resolver could fail AFTER creation. Never retry a mutation on this basis.
            if mutation:
                raise AmbiguousDelivery()
            raise RemoteError("Buffer GraphQL query failed")
        if not isinstance(data.get("data"), dict):
            if mutation:
                raise AmbiguousDelivery()
            raise RemoteError("Buffer response missing data")
        return data["data"]

    def channel_info(self, now):
        # Do not reuse old eligibility if refreshing the channel fails or is inconsistent.
        self._x_character_limit = None
        self._x_subscription_verified = False
        self._x_account_id = None
        data = self.query(
            """query($input: ChannelInput!) {
          channel(input:$input) {
            id organizationId service serviceId timezone isQueuePaused isDisconnected isLocked
            metadata { __typename ... on TwitterMetadata { subscriptionType } }
          }
        }""",
            {"input": {"id": self.channel}},
            now,
        )
        return self._validate_channel(data["channel"])

    def _validate_channel(self, channel):
        if (
            not isinstance(channel, dict) or channel.get("id") != self.channel
            or any(type(channel.get(flag)) is not bool for flag in ("isQueuePaused", "isDisconnected", "isLocked"))
            or not isinstance(channel.get("timezone"), str)
        ):
            raise RemoteError("Buffer channel response inconsistent")
        if channel["organizationId"] != self.organization or channel["service"] != "twitter":
            raise ValueError("Configured Buffer channel is not the expected X channel")
        if channel["isDisconnected"] or channel["isLocked"]:
            raise DefinitiveRejection()
        account = channel.get("serviceId")
        self._x_account_id = account if isinstance(account, str) and re.fullmatch(r"[1-9][0-9]{0,24}", account) else None
        metadata = channel.get("metadata")
        subscription = (
            metadata.get("subscriptionType")
            if isinstance(metadata, dict) and metadata.get("__typename") == "TwitterMetadata"
            else None
        )
        if isinstance(subscription, str):
            subscription = subscription.strip().casefold()
            # These are the paid tiers named by X and Buffer's published API limit guide.
            if subscription in ("basic", "premium", "premium+"):
                self._x_character_limit = 25000
                self._x_subscription_verified = True
            elif subscription == "free":
                self._x_character_limit = 280
                self._x_subscription_verified = True
        if self._x_character_limit is None:
            self._x_character_limit = 280
        return channel

    def ensure_platform_length(self, text, now):
        """Check real X limits without rewriting or truncating authored content."""
        length = weighted_length(text)
        if length <= 280:
            # Old responses lacking metadata remain sufficient for ordinary X posts.
            return
        if length > 25000:
            raise PlatformLengthRejected(length, 25000)
        if self._x_character_limit is None:
            self.channel_info(now)
        if length > self._x_character_limit:
            raise PlatformLengthRejected(
                length, self._x_character_limit,
                eligibility_unknown=not self._x_subscription_verified,
            )

    def list_posts(self, filters, now, first_page=None):
        after, result = None, []
        b = self.cfg["buffer"]
        for _ in range(b["max_pages"]):
            if first_page is not None:
                page, first_page = first_page, None
            else:
                data = self.query(
                    LIST,
                    {
                        "input": {
                            "organizationId": self.organization,
                            "filter": {"channelIds": [self.channel], **filters},
                        },
                        "first": b["page_size"],
                        "after": after,
                    },
                    now,
                )
                page = data["posts"]
            result.extend(e["node"] for e in page["edges"])
            if not page["pageInfo"]["hasNextPage"]:
                return result
            cursor = page["pageInfo"]["endCursor"]
            if not cursor or cursor == after:
                raise RemoteError("Invalid Buffer pagination")
            after = cursor
        # Never treat a truncated result as a full queue or proof of non-delivery.
        raise RemoteError("Buffer pagination exceeds configured limit")

    def snapshot(self, now, since):
        if self.cfg["buffer"].get("batch_snapshot_reads") is True:
            return self._batched_snapshot(now, since)
        channel = self.channel_info(now)
        queue = self.list_posts({"status": ["scheduled", "sending"]}, now)
        recent = self.list_posts({"startDate": iso(since)}, now)
        return {
            "channel": channel,
            "posts": list({p["id"]: p for p in queue + recent}.values()),
            "queue": queue,
        }

    def _batched_snapshot(self, now, since):
        """Batch the three read-only first pages; keep all pagination and checks."""
        self._x_character_limit = None
        self._x_subscription_verified = False
        self._x_account_id = None
        fields = "edges { node { " + FIELDS + " } } pageInfo { hasNextPage endCursor }"
        query = ("query($channel: ChannelInput!, $queue: PostsInput!, "
                 "$recent: PostsInput!, $first: Int!) { "
                 "channel(input:$channel) { id organizationId service serviceId timezone "
                 "isQueuePaused isDisconnected isLocked "
                 "metadata { __typename ... on TwitterMetadata { subscriptionType } } } "
                 "queue: posts(input:$queue, first:$first) { " + fields + " } "
                 "recent: posts(input:$recent, first:$first) { " + fields + " } }")
        queue_filter = {"status": ["scheduled", "sending"]}
        recent_filter = {"startDate": iso(since)}
        def input_for(filters):
            return {"organizationId": self.organization,
                    "filter": {"channelIds": [self.channel], **filters}}
        data = self.query(query, {"channel": {"id": self.channel},
                                 "queue": input_for(queue_filter),
                                 "recent": input_for(recent_filter),
                                 "first": self.cfg["buffer"]["page_size"]}, now)
        channel = self._validate_channel(data["channel"])
        if not isinstance(data.get("queue"), dict) or not isinstance(data.get("recent"), dict):
            raise RemoteError("Buffer snapshot response inconsistent")
        queue = self.list_posts(queue_filter, now, first_page=data["queue"])
        recent = self.list_posts(recent_filter, now, first_page=data["recent"])
        return {"channel": channel, "queue": queue,
                "posts": list({p["id"]: p for p in queue + recent}.values())}

    def daily_limits(self, day, now):
        r = self.query(
            """query($input: DailyPostingLimitsInput!) {
          dailyPostingLimits(input:$input) { channelId isAtLimit limit scheduled sent }
        }""",
            {"input": {"channelIds": [self.channel], "date": iso(day)}},
            now,
        )
        limits = r["dailyPostingLimits"]
        if len(limits) != 1 or limits[0]["channelId"] != self.channel:
            raise RemoteError("Buffer daily limit response inconsistent")
        return limits[0]

    def daily_limits_batch(self, days, now):
        """Same official limits in one read, leaving quota for performance reads."""
        if not isinstance(days, dict) or not 1 <= len(days) <= 3:
            raise ValueError("Bounded distinct posting days required")
        declarations, fields, variables = [], [], {}
        for index, (key, due) in enumerate(days.items()):
            if not isinstance(key, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", key):
                raise ValueError("Invalid posting day")
            declarations.append(f"$d{index}: DailyPostingLimitsInput!")
            fields.append(f"d{index}: dailyPostingLimits(input:$d{index}) "
                          "{ channelId isAtLimit limit scheduled sent }")
            variables[f"d{index}"] = {"channelIds": [self.channel], "date": iso(due)}
        raw = self.query("query(" + ",".join(declarations) + ") { " + " ".join(fields) + " }", variables, now)
        result = {}
        for index, key in enumerate(days):
            rows = raw.get(f"d{index}")
            if not isinstance(rows, list) or len(rows) != 1 or rows[0].get("channelId") != self.channel:
                raise RemoteError("Buffer daily limit response inconsistent")
            result[key] = rows[0]
        return result

    def share_now(self, post, now):
        """Create one post with Buffer's shareNow mode. There is no idempotency key."""
        return self.create(post, now, now, immediate=True)

    def share_queued(self, remote_id, now):
        """Move one existing scheduled post to shareNow. This does not create another post."""
        if not isinstance(remote_id, str) or not remote_id or len(remote_id) > 256:
            raise DefinitiveRejection()
        variables = {"input": {"id": remote_id, "mode": "shareNow", "schedulingType": "automatic"}}
        edit = (
            """mutation($input: EditPostInput!){editPost(input:$input){__typename
            ... on PostActionSuccess {post{ %s }} ... on MutationError {message}}}"""
            % FIELDS
        )
        data = self.query(edit, variables, now, mutation=True)
        result = data.get("editPost", {})
        if not isinstance(result, dict):
            raise AmbiguousDelivery()
        if result.get("__typename") == "PostActionSuccess":
            remote = result.get("post", {})
            delay = immediate_delay_seconds(remote, now)
            if (not isinstance(remote, dict) or remote.get("id") != remote_id
                    or remote.get("channelId") != self.channel or delay is None):
                raise AmbiguousDelivery()
            return {**remote, "_immediate_delay_seconds": delay}
        if result.get("__typename") == "LimitReachedError":
            raise QueueFull()
        if result.get("__typename") in ("UnexpectedError", "RestProxyError"):
            raise AmbiguousDelivery()
        if result.get("message"):
            raise DefinitiveRejection()
        raise AmbiguousDelivery()

    def create(self, post, due, now, *, immediate=False):
        publication = publication_for(post)
        # The native quote carries the original's own media and attribution.
        # Do not also upload those assets as if they belonged to our commentary.
        evidence = json.loads(post.get('evidence_json', '{}'))
        central, postbox = evidence.get('central_review'), evidence.get('github_postbox')
        if postbox is not None or post.get('review_mode') == 'github_postbox':
            from .github_postbox import approval_reason as postbox_reason
            from .pipeline import Pipeline
            if postbox_reason(Pipeline(self.cfg, self.db, None, None, self, self.http), post, now):
                raise AttachmentUnavailable()
        if central:
            from .central_content import approval_reason
            from .pipeline import Pipeline
            verifier = Pipeline(self.cfg, self.db, None, None, self, self.http)
            if approval_reason(verifier, post, now):
                raise AttachmentUnavailable()
        if postbox:
            from .github_postbox import delivery_assets
            try:
                media = delivery_assets(self.db, post, due, now)
            except Exception:
                raise AttachmentUnavailable() from None
        elif central and central.get('media'):
            from .central_content_media import delivery_assets
            try:
                media = delivery_assets(self.db, post, due, now)
            except Exception:
                raise AttachmentUnavailable() from None
        else:
            media = [] if publication["quote_id"] else self._source_media(post, now=max(now, due))
        self.ensure_platform_length(publication["text"], now)
        assets = []
        for item in media:
            if item["type"] == "video":
                # X does not support custom video thumbnails in Buffer's API.
                assets.append({"video": {"url": item["url"]}})
            else:
                image = {"url": item["url"]}
                if item.get("alt_text"):
                    image["metadata"] = {"altText": item["alt_text"]}
                assets.append({"image": image})
        variables = {
            "input": {
                "channelId": self.channel,
                "text": publication["text"],
                "assets": assets,
                "needsApproval": False,
                "saveToDraft": False,
                "aiAssisted": True,
                "schedulingType": "automatic",
                "mode": "shareNow" if immediate else "customScheduled",
            }
        }
        if not immediate:
            variables["input"]["dueAt"] = iso(due)
        if publication["quote_id"]:
            variables["input"]["metadata"] = {"twitter": {"retweet": {
                "id": publication["quote_id"], "comment": publication["text"],
            }}}
        data = self.query(CREATE, variables, now, mutation=True)
        result = data.get("createPost", {})
        fallback = False
        if assets and media_input_rejected(result):
            if central or postbox:
                # The approved central revision includes this asset. A text-only
                # fallback requires a new revision and renewed owner approval.
                raise AttachmentUnavailable()
            # Only a definite media input rejection permits a corrected create.
            # Timeouts/GraphQL/unknown errors may have created a post: never retry them.
            if self.media_fallback_guard is not None:
                self.media_fallback_guard()
            elif self.db.paused()["paused"]:
                raise BudgetExceeded("publication_paused")
            self.db.event("source_media_fallback", "media_rejected: retrying text with source links", now, "info")
            variables = {"input": {**variables["input"], "assets": []}}
            data = self.query(CREATE, variables, now, mutation=True)
            result = data.get("createPost", {})
            fallback = True
        if not isinstance(result, dict):
            raise AmbiguousDelivery()
        if result.get("__typename") == "PostActionSuccess":
            remote = result.get("post", {})
            # A malformed success can still have caused a side effect: never retry.
            from .util import parse_date

            delay = immediate_delay_seconds(remote, now) if immediate else None
            if (
                not isinstance(remote, dict)
                or not remote.get("id")
                or remote.get("channelId") != self.channel
                or not matches_publication(remote, publication)
                or (delay is None if immediate else parse_date(remote.get("dueAt")) != due)
            ):
                raise AmbiguousDelivery()
            if immediate:
                remote = {**remote, "_immediate_delay_seconds": delay}
            if media:
                remote = {**remote, "_media_delivery": "text_fallback" if fallback else "attached"}
            return remote
        if result.get("__typename") == "LimitReachedError":
            raise QueueFull()
        if result.get("__typename") in ("UnexpectedError", "RestProxyError"):
            raise AmbiguousDelivery()
        if result.get("message"):
            raise DefinitiveRejection()
        raise AmbiguousDelivery()

    def _source_media(self, post, *, now=None):
        """Use only recorded attachments from cited evidence with public attribution."""
        try:
            evidence = json.loads(post.get("evidence_json", "{}"))
        except (TypeError, ValueError):
            return []
        if not isinstance(evidence, dict):
            return []
        claims, news = evidence.get("claims", []), evidence.get("news", [])
        if not isinstance(claims, list) or not isinstance(news, list):
            return []
        cited = {claim.get("source_id") for claim in claims
                 if isinstance(claim, dict) and isinstance(claim.get("source_id"), str)}
        source_lines = set(post["text"].splitlines())
        candidates = [item for item in news[:100] if isinstance(item, dict)
                      and isinstance(item.get("id"), str) and item["id"] in cited
                      and isinstance(item.get("url"), str) and item["url"] in source_lines]
        if "attachment_intent" in evidence:
            try:
                expected = validate_attachment_intent(evidence, post["text"])
                selected = select_post_media(candidates, self.cfg, now=now, explicit_only=True)
                if [media_fingerprint(m) for m in selected] != [media_fingerprint(m) for m in expected]:
                    raise ValueError("Current authorization or selected asset changed")
            except (TypeError, ValueError, KeyError):
                raise AttachmentUnavailable() from None
            return selected
        recorded = normalize_media(evidence.get("media", []))
        approved = {(item["type"], item["url"], item["source_url"]) for item in recorded}
        return [item for item in select_post_media(candidates, self.cfg, now=now)
                if (item["type"], item["url"], item["source_url"]) in approved]

    def get_post(self, post_id, now):
        return self.query(
            "query($input:PostInput!){ post(input:$input){ " + FIELDS + " } }",
            {"input": {"id": post_id}},
            now,
        )["post"]

    def discover(self, now):
        return self.query("{ account { organizations { id name } } }", {}, now)

    def channels(self, organization, now):
        return self.query(
            "query($input:ChannelsInput!){ channels(input:$input){id name service timezone isQueuePaused} }",
            {"input": {"organizationId": organization}},
            now,
        )
