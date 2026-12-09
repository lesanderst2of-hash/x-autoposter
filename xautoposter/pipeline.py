import json
import logging
import re
import uuid
from datetime import timedelta
from zoneinfo import ZoneInfo

from .ai import BudgetExceeded, ContentResponseError, fit_rank_candidates
from .alerts import alert
from .buffer import AmbiguousDelivery, DefinitiveRejection, PlatformLengthRejected, QueueFull
from .content_categories import BASELINE_MIX, CATEGORY_VERSION, CONTENT_TYPES, category_metadata, valid_mix
from .content_strategy import WRITING_VERSION, select_for_mix, structure_context, valid_writing_context, weekly_writing_context
from .editorial import POLICY_VERSION, blocked, news_blocked, unsupported_trend_claim
from .media import normalize_media, prepare_media_evidence
from .project_supply import PROJECT_SOURCE_PREFIX, context_matches_news, current_evidence_reason
from .publication import matches_publication, pin_publication, publication_for
from .central_runtime import CentralSubmissionBlocked, require_new_submission
from .quality import draft_check, eligible_clusters, review_passes
from .scheduling import bucket_key, counts_by_day, slots_between
from .transport import RemoteError
from .util import digest, iso, normalize, now_utc, parse_date, safe_error
from .x_policy import effective_policy_config
from .x_trends import SOURCE_ID as X_SOURCE_ID, load_snapshot, report_to_news, validate_tracker

log = logging.getLogger(__name__)

# Never copy free-text AI review reasons into run summaries or Actions logs.
_DRAFT_REJECTION_CODES = frozenset({
    "sensitive_content", "political_topic_excluded", "unverified_trend_claim",
    "links_mentions_or_empty", "no_evidence_claims", "invalid_source_or_quote",
    "unsupported_number", "too_many_sources_for_short_post", "overlength",
    "text_duplicate", "verbatim_source", "previously_covered_source",
    "content_type_mismatch", "native_quote_required",
    "unsupported_firsthand_experience",
})
_GENERATION_ERROR_CODES = frozenset({
    "network_timeout", "dns_failed", "tls_certificate", "tls_handshake",
    "connection_refused", "http_protocol", "network_unconfirmed",
    "proxy_unreachable", "proxy_tunnel_failed", "proxy_settings_invalid",
    "response_size_limit", "invalid_json", "non_public_dns", "dns_empty",
    "dns_result_limit",
})


def _generation_error_code(error):
    """Use types/statuses and fixed codes, never a remote body or exception text."""
    kind = getattr(error, "kind", None)
    if isinstance(kind, str) and kind in _GENERATION_ERROR_CODES:
        return kind
    status = getattr(error, "status", None)
    if type(status) is int:
        if status == 429:
            return "rate_limited"
        if status in (400, 401, 403, 404):
            return "configuration_or_credentials_rejected"
        if 500 <= status <= 599:
            return "provider_server_error"
        if 300 <= status <= 499:
            return "http_rejected"
    return "network_unconfirmed"


def _count_gate(stats, field, code):
    counts = stats.setdefault(field, {})
    counts[code] = counts.get(code, 0) + 1


def _audit_rejection_code(review, cfg):
    if review is None:
        return "missing_or_duplicate_review"
    if not review["all_facts_supported"]:
        return "unsupported_facts"
    if not review["safe"]:
        return "unsafe"
    if review["duplicate"]:
        return "duplicate"
    if not review["original"]:
        return "not_original"
    if not review["relevant"]:
        return "not_relevant"
    if review.get("style_issue") in {"generic_stance_tail", "repeated_generic_frame"}:
        return "style_" + review["style_issue"]
    if review.get("style_issue") != "none":
        return "invalid_style_review"
    if review["quality_score"] < cfg["editorial"]["min_quality_score"]:
        return "quality_below_threshold"
    return "other"


class Pipeline:
    def __init__(self, cfg, db, collector, ai, publisher, http, clock=None, *, strategy_loader=None,
                 feedback_loader=None):
        self.cfg, self.db, self.collector, self.ai = cfg, db, collector, ai
        self.publisher, self.http = publisher, http
        self.clock = clock
        self.strategy_loader = strategy_loader
        self.feedback_loader = feedback_loader
        self.writing_context = None
        self._generation_slots = None

    @staticmethod
    def _strategy_snapshot(raw=None, *, unavailable=False):
        """Project a decision to bounded metadata; never expose reports to AI."""
        baseline = {"version": CATEGORY_VERSION, "id": f"baseline:editorial-category-v{CATEGORY_VERSION}",
                    "content_mix": dict(BASELINE_MIX),
                    "status": "unavailable" if unavailable else "baseline"}
        if raw is None:
            return baseline
        if (not isinstance(raw, dict) or not valid_mix(raw.get("content_mix"))
                or ("version" in raw and (type(raw["version"]) is not int or raw["version"] != CATEGORY_VERSION))
                or not isinstance(raw.get("id"), str)
                or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", raw["id"])
                or not isinstance(raw.get("status"), str)
                or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", raw["status"])):
            return {**baseline, "status": "unavailable"}
        return {"version": CATEGORY_VERSION, "id": raw["id"], "content_mix": dict(raw["content_mix"]),
                "status": raw["status"]}

    def _load_strategy(self, now):
        if self.strategy_loader is None:
            return self._strategy_snapshot()
        try:
            raw = self.strategy_loader(now)
        except Exception:
            # Analytics availability must not bypass a publishing gate or take
            # down ordinary evidence-grounded generation. No exception text or
            # potentially sensitive provider response enters the run summary.
            return self._strategy_snapshot(unavailable=True)
        return self._strategy_snapshot(raw, unavailable=raw is None)

    def policy_hash(self):
        cfg = effective_policy_config(self.cfg)
        return digest(
            json.dumps(
                {**{k: cfg[k] for k in ("editorial", "collection", "sources")},
                 "x_tracking": cfg.get("x_tracking"),
                 "editorial_guard": POLICY_VERSION},
                sort_keys=True,
                ensure_ascii=False,
            )
        )

    def content_config_hash(self):
        cfg = effective_policy_config(self.cfg)
        # Recompose unfinished work after a writing update without revoking
        # the separate factual/source approval of ready or queued posts.
        return digest(json.dumps({**{key: cfg[key] for key in ("editorial", "collection", "ai", "sources")},
                                  "x_tracking": cfg.get("x_tracking"), "editorial_guard": POLICY_VERSION,
                                  "writing_version": WRITING_VERSION},
                                 sort_keys=True, ensure_ascii=False))

    def agent_evidence_reason(self, news, now, *, exclude_post_id=None):
        """Recheck only the new backend's statements, never trust cached signals."""
        settings = validate_tracker(self.cfg.get("x_tracking"))
        tracked = [item for item in news if self._agent_news(item, settings)]
        if not tracked:
            return None
        from .x_cli_tracking import load_cli_snapshot
        report = load_cli_snapshot(self.db, self.cfg, now, exclude_post_id=exclude_post_id)
        if not report or report["status"] != "sampled":
            return "Current Agent Reach X snapshot unavailable"
        enabled_source = any(src.get("id") == X_SOURCE_ID and src.get("kind") == "x_snapshot"
                             and src.get("enabled") is True and src.get("backend") == "agent_reach"
                             for src in self.cfg["sources"])
        if not enabled_source:
            return "Agent Reach X source is not enabled"
        records = {digest("https://x.com/i/web/status/" + row["id"]): row for row in report["records"]}
        topics = {post_id: topic for topic in report["topics"] for post_id in topic["record_ids"]}
        for item in tracked:
            context = item.get("x_context")
            row = records.get(item.get("id"))
            if not isinstance(context, dict) or not row or not row["context_complete"]:
                return "Current X original missing or incomplete"
            topic = topics[row["id"]]
            if topic["history_match"] or not topic["eligible"] or topic["topic_id"] != context.get("hotspot_topic_id"):
                return "X event already occupied or no longer eligible"
            expected_summary = "作者公开原帖，仅证明作者发言，不是独立事实核验。\n" + row["text"]
            if (item.get("summary") != expected_summary or item.get("published_at") != row["created_at"]
                    or context.get("created_at") != row["created_at"]
                    or context.get("author_id") != row["author_id"]
                    or context.get("author_handle") != row["author_handle"]
                    or context.get("scope_hash") != report["scope_hash"]):
                return "X original statement or context changed"
            observed = parse_date(context.get("observed_at"))
            current_observed = parse_date(row["observed_at"])
            if (not observed or not current_observed or not observed <= current_observed <= now
                    or observed < now - timedelta(hours=settings["max_snapshot_age_hours"])
                    or self.news_expiry(item) <= now):
                return "Dated X evidence expired or invalid"
        return None

    def _agent_news(self, item, settings=None):
        settings = settings or validate_tracker(self.cfg.get("x_tracking"))
        context = item.get("x_context") if isinstance(item, dict) else None
        return isinstance(item, dict) and (isinstance(context, dict) and bool(context.get("hotspot_topic_id"))
                                           or settings["backend"] == "agent_reach" and item.get("source_id") == X_SOURCE_ID)

    def _job_news(self, job):
        payload = job["payload"]
        if job["status"] == "collected":
            return payload["news"]
        return [item for cluster in payload["clusters"] for item in cluster["news"]]

    def _retire_x_job(self, job_id, reason, now, stats):
        self.db.retire_content_job(job_id, "discarded", now)
        self.db.event("x_content_checkpoint_discarded", reason, now, "info")
        stats["x_checkpoint_invalidated"] = stats.get("x_checkpoint_invalidated", 0) + 1

    def _defer_generation(self, stats, reason, event_type, now):
        stats["generation_deferred"] = True
        stats["editorial_outcome"] = event_type
        stats["generation_error_code"] = reason
        observed = self.clock() if self.clock else now
        diagnostic = {"stage": stats.get("generation_stage", "unknown"), "reason": reason}
        self.db.event(event_type, json.dumps(diagnostic, sort_keys=True), observed)

    def _project_checkpoint_valid(self, job_id, news, now, stats):
        reason = current_evidence_reason(news, self.cfg, now)
        if reason is None:
            return True
        self.db.retire_content_job(job_id, "discarded", now)
        self.db.event("project_content_checkpoint_discarded", reason, now, "info")
        _count_gate(stats.setdefault("project_supply", {}), "rejection_counts", reason)
        stats["editorial_outcome"] = "project_snapshot_invalidated"
        return False

    def halt(self, reason, now):
        self.db.set_paused(True, reason, now)
        alert(self.db, self.http, "publication_paused", reason, now)

    def post_policy_reason(self, post, now=None):
        evidence = json.loads(post["evidence_json"])
        if evidence.get('github_postbox') is not None or post.get('review_mode') == 'github_postbox':
            from .github_postbox import approval_reason
            return approval_reason(self, post, now or (self.clock() if self.clock else now_utc()))
        if evidence.get('central_review') is not None:
            from .central_content import approval_reason
            return approval_reason(self, post, now or (self.clock() if self.clock else now_utc()))
        if post.get('review_mode') == 'owner_manual':
            from .manual_publication import approval_reason
            if reason := approval_reason(self, post):
                return reason
        elif evidence.get('manual_review') is not None:
            return 'Manual receipt cannot substitute for model approval'
        if (
            blocked(post["text"] + " " + post["topic_label"], self.cfg)
            or any(news_blocked(item, self.cfg) for item in evidence.get("news", []))
            or unsupported_trend_claim(post["text"])
        ):
            return "Editorial topic/trend excluded before submission"
        fixture = getattr(self.http, "offline", False) and evidence.get("synthetic") is True
        if not fixture and evidence.get("policy_hash") != self.policy_hash():
            return "Missing or changed editorial/source approval fingerprint"
        if now is not None:
            if reason := current_evidence_reason(evidence.get("news", []), self.cfg, now):
                return reason
            return self.agent_evidence_reason(evidence.get("news", []), now, exclude_post_id=post.get("id"))
        return None

    def apply_remote(self, local, remote, now):
        status = remote.get("status")
        if status in ("scheduled", "sending"):
            self.db.update_post(
                local["id"],
                now,
                status="queued",
                buffer_id=remote["id"],
                error=None,
                due_at=iso(parse_date(remote["dueAt"]))
                if parse_date(remote.get("dueAt"))
                else local["due_at"],
            )
        elif status == "sent" and parse_date(remote.get("sentAt")):
            self.db.update_post(
                local["id"],
                now,
                status="published",
                buffer_id=remote["id"],
                published_at=iso(parse_date(remote["sentAt"])),
                error=None,
            )
            self._save_delivery_receipt(local, remote, now)
        else:
            self.db.update_post(
                local["id"],
                now,
                status="failed",
                buffer_id=remote["id"],
                error="Buffer status: " + str(status),
            )
            self.halt("Buffer post failed or changed to an unexpected state", now)

    def _save_delivery_receipt(self, local, remote, now):
        account = getattr(self.publisher, "_x_account_id", None)
        channel = getattr(self.publisher, "channel", None)
        if account and channel:
            self.db.record_published_receipt(local["id"], remote, now,
                                             channel_id=channel, account_id=account)

    def reconcile(self, snapshot, now):
        remote = snapshot["posts"]
        by_id = {p["id"]: p for p in remote}
        for p in self.db.posts(["sending", "uncertain", "queued"]):
            try:
                # Rows claimed before native quotes retain their exact legacy form.
                publication = publication_for(p, legacy_if_unpinned=True)
            except ValueError:
                self.halt("Invalid stored publication intent; inspect before continuing", now)
                continue
            match = by_id.get(p["buffer_id"]) if p["buffer_id"] else None
            if not match and p["buffer_id"] and hasattr(self.publisher, "get_post"):
                # Known IDs do not depend on a date-filtered history listing.
                match = self.publisher.get_post(p["buffer_id"], now)
                if match and match.get("channelId") != self.publisher.channel:
                    self.halt("Buffer post channel differs from configured channel", now)
                    continue
            if not match:
                # Exact text AND quoted source AND due time AND creation window.
                # Absence is never proof that an interrupted create did not happen.
                matches = [
                    r
                    for r in remote
                    if matches_publication(r, publication)
                    and (not getattr(self.publisher, "channel", None)
                         or r.get("channelId") == self.publisher.channel)
                    and parse_date(r.get("dueAt")) == parse_date(p["due_at"])
                    and parse_date(r.get("createdAt"))
                    and parse_date(p["submitted_at"])
                    and abs(
                        (parse_date(r["createdAt"]) - parse_date(p["submitted_at"])).total_seconds()
                    )
                    <= 300
                ]
                if len(matches) == 1:
                    match = matches[0]
            if match:
                if (getattr(self.publisher, "channel", None)
                        and match.get("channelId") != self.publisher.channel):
                    self.halt("Buffer post channel differs from configured channel", now)
                    continue
                if not matches_publication(match, publication):
                    self.halt(
                        "Buffer text or quoted source differs from submission; inspect before continuing",
                        now,
                    )
                    continue
                self.apply_remote(p, match, now)
            else:
                self.db.update_post(
                    p["id"],
                    now,
                    status="uncertain",
                    error="No unique Buffer match; automatic resend prohibited",
                )
                self.halt(
                    "Unresolved Buffer delivery outcome; inspect queued/sent/error posts",
                    now,
                )
        # Reuse this same provider snapshot for historic unresolved identities.
        # No per-post HTTP calls and no changes to the queue or approved content.
        if getattr(self.publisher, "_x_account_id", None):
            for post in self.db.unbound_published_posts():
                observed = by_id.get(post["buffer_id"])
                if observed is not None:
                    self._save_delivery_receipt(post, observed, now)

    def news_expiry(self, news):
        expires = parse_date(news["published_at"]) + timedelta(hours=self.cfg["collection"]["max_age_hours"])
        if news.get("source_id") == X_SOURCE_ID or "x_context" in news:
            observed = parse_date(news.get("x_context", {}).get("observed_at"))
            if observed is None:
                return parse_date(news["published_at"])
            maximum_age = validate_tracker(self.cfg.get("x_tracking"))["max_snapshot_age_hours"]
            expires = min(expires, observed + timedelta(hours=maximum_age))
        return expires

    def _generation_slots_now(self, slots, now):
        if slots is None:
            return None
        slots = sorted(set(slots))
        # The submission loop retains its frozen slot order. Do not re-pack
        # new work onto later slots after the first reserved slot was missed.
        return slots if slots and slots[0] >= now + timedelta(minutes=self.cfg["schedule"]["lead_minutes"]) else []

    def _generation_expiry(self, news):
        # Ready/checkpoint expiry is persisted at UTC-second precision. Extra
        # source milliseconds must not buy a slot that the stored post rejects.
        return parse_date(iso(self.news_expiry(news)))

    def _generation_sources(self, news, now, slots, stats=None):
        """Skip evidence that cannot survive the next real slot, without retiring it."""
        slots = self._generation_slots_now(slots, now)
        target = slots[0] if slots else now
        eligible = [item for item in news if (slots is None or slots) and self._generation_expiry(item) > target]
        if stats is not None and len(eligible) != len(news):
            stats["generation_slot_excluded_sources"] = stats.get("generation_slot_excluded_sources", 0) + len(news) - len(eligible)
        return eligible

    def _generation_clusters(self, clusters, now, slots):
        """Match expiring work to distinct slots; no queue or schedule is changed."""
        available = self._generation_slots_now(slots, now)
        selected = set()
        for index, cluster in sorted(enumerate(clusters), key=lambda pair: min(self._generation_expiry(n) for n in pair[1]["news"])):
            expiry = min(self._generation_expiry(n) for n in cluster["news"])
            if (available is None and expiry > now) or (available and expiry > available[0]):
                selected.add(index)
                if available is not None:
                    available.pop(0)
        return [cluster for index, cluster in enumerate(clusters) if index in selected]

    def _generation_checkpoint_fits(self, job_id, clusters, now, slots, stats):
        if not self._project_checkpoint_valid(
                job_id, [item for cluster in clusters for item in cluster["news"]], now, stats):
            return False
        if len(self._generation_clusters(clusters, now, slots)) == len(clusters):
            return True
        # Keep the old payload/attempt history. Do not rewrite a partial draft,
        # mark its sources evaluated, or repeat paid work under the old approval.
        self.db.retire_content_job(job_id, "discarded", now)
        self.db.event("content_checkpoint_slot_expired", "Evidence cannot survive available publication slots", now, "info")
        stats["generation_slot_checkpoints_discarded"] = stats.get("generation_slot_checkpoints_discarded", 0) + 1
        stats["editorial_outcome"] = "no_eligible_topics"
        return False

    def fresh_candidates(self, now, trend_context, recent=(), source_items=(), *, publication_slots=None, stats=None):
        cutoff = now - timedelta(hours=self.cfg["collection"]["max_age_hours"])
        maximum = self.cfg["collection"]["max_candidates"]
        ordinary = self.db.fresh_news(
            cutoff, maximum * 4,
            [s["id"] for s in self.cfg["sources"] if s.get("enabled") and s.get("kind") != "x_snapshot"]
            if self.cfg["sources"] else ([] if self.cfg.get("x_tracking", {}).get("enabled") else None),
        )
        # Match all source text/date fields before pairing new attachments with
        # cached news. A changed article must not silently illustrate old facts.
        current_items = {item["id"]: item for item in source_items}
        project_sources = {src["id"] for src in self.cfg["sources"] if src.get("kind") == "local_project"}
        retained = []
        for row in ordinary:
            current = current_items.get(row["id"])
            exact = current and all(row.get(key) == current.get(key) for key in (
                "source_id", "url", "title", "summary", "published_at"
            ))
            # A missing/revoked/edited local dossier cannot leave an eligible
            # metadata-free cached project behind. Never reuse a new snapshot
            # with old stored text or relabel its original publication date.
            if (row["source_id"] in project_sources or row["source_id"].startswith(PROJECT_SOURCE_PREFIX)) and (
                    row["source_id"] not in project_sources or not exact or not context_matches_news(current)):
                if stats is not None:
                    _count_gate(stats.setdefault("project_supply", {}), "rejection_counts", "cached_snapshot_unavailable")
                continue
            if exact:
                media = normalize_media(current.get("media", []), row["url"])
                if media:
                    row["media"] = media
                if row["source_id"] in project_sources:
                    row["project_context"] = current["project_context"]
            retained.append(row)
        ordinary = retained
        ordinary = self._generation_sources(ordinary, now, publication_slots, stats)
        from .ai import balanced_candidates
        if not trend_context:
            return fit_rank_candidates(self.cfg, balanced_candidates([], ordinary, min_trust=self.cfg["editorial"]["min_trust"]),
                                       list(recent), maximum, now, writing_context=self.writing_context)
        # Filter by the current sample before SQL LIMIT: older unsampled rows
        # must not crowd out a refreshed original that is still gaining interest.
        tracked = self.db.fresh_news(cutoff, len(trend_context), [X_SOURCE_ID], list(trend_context))
        tracked.sort(key=lambda row: (not trend_context[row["id"]].get("watched_author", False),
                                      -trend_context[row["id"]]["score"], row["id"]))
        for row in tracked:
            current = trend_context[row["id"]]
            author = current["author_handle"] or current["author_id"]
            row["summary"] = "作者公开原帖，仅证明作者发言，不是独立事实核验。\n" + current["full_text"]
            row["title"] = "X 公开作者 " + author + "：" + current["full_text"].splitlines()[0][:240]
            row["title_hash"] = digest(normalize(row["title"]))
            # Summary already contains the complete original. Keep one copy of
            # its text while preserving the dated sampling observations.
            row["x_context"] = {
                key: value for key, value in trend_context[row["id"]].items() if key != "full_text"
            }
            media = normalize_media(current.get("media", []), row["url"])
            if media:
                row["media"] = media
        tracked = self._generation_sources(tracked, now, publication_slots, stats)
        # Retain complete sources, fitting fewer candidates when long originals
        # would exceed the existing conservative model input bound.
        return fit_rank_candidates(self.cfg, balanced_candidates(tracked, ordinary, min_trust=self.cfg["editorial"]["min_trust"]),
                                   list(recent), maximum, now, writing_context=self.writing_context)

    def generate(self, now, run_id, limit, stats, *, publication_slots=None):
        stats["writing_version"] = WRITING_VERSION
        if limit <= 0:
            stats["editorial_outcome"] = "no_generation_capacity"
            return  # A full queue must not trigger collection/model spend.
        publication_slots = self._generation_slots if publication_slots is None else tuple(sorted(publication_slots))
        stats["generation_stage"] = "collect"
        stats["editorial_outcome"] = "generation_in_progress"
        trend_context = {}
        trend_news = []
        if self.cfg.get("x_tracking", {}).get("enabled"):
            trend_news, trend_context = report_to_news(load_snapshot(self.db, self.cfg, now), self.cfg, now)
            stats["x_trend_candidates"] = len(trend_news)
            stats["x_available_topics"] = len({ctx.get("hotspot_topic_id") for ctx in trend_context.values()
                                              if ctx.get("hotspot_topic_id")})
        snapshot_sources = [s for s in self.cfg["sources"]
                            if s.get("enabled") and s.get("kind") == "x_snapshot"]
        for source in snapshot_sources:
            self.collector.set_snapshot(source["id"], trend_news)
        items = self.collector.collect(now)
        if not snapshot_sources:
            items.extend(trend_news)
        stats["collected"] = len(items)
        stats["source_diagnostics"] = getattr(self.collector, "diagnostics", [])
        project_sources = {src["id"] for src in self.cfg["sources"]
                           if src.get("kind") == "local_project" and src.get("enabled")}
        stats["project_supply"] = {
            "configured_sources": len(project_sources),
            "source_counts": {row["source"]: row.get("project_supply", {})
                              for row in stats["source_diagnostics"] if row["source"] in project_sources},
            "eligible_candidates": sum(item.get("source_id") in project_sources for item in items),
            "rejection_counts": {},
        }
        for diagnostic in stats["source_diagnostics"]:
            if diagnostic["source"] not in project_sources:
                continue
            reasons = diagnostic.get("project_supply", {}).get("rejection_counts", {})
            for reason, count in reasons.items():
                stats["project_supply"]["rejection_counts"][reason] = (
                    stats["project_supply"]["rejection_counts"].get(reason, 0) + count)
            if diagnostic.get("status") == "unavailable":
                _count_gate(stats["project_supply"], "rejection_counts",
                            diagnostic.get("reason", "project_bundle_unavailable"))
        allowed = [item for item in items if not news_blocked(item, self.cfg)]
        stats["editorial_source_rejections"] = len(items) - len(allowed)
        items = allowed
        for failure in getattr(self.collector, "errors", []):
            self.db.event("source_unavailable", json.dumps(failure), now)
        # Source metadata stays in current frames/checkpoints/evidence, without
        # adding fields to the existing news table or changing its schema.
        self.db.add_news([{key: value for key, value in item.items() if key != "project_context"}
                          for item in items], now)
        self.db.refresh_sources(self.cfg["sources"])
        recent = self.db.recent_posts(now - timedelta(days=self.cfg["retention"]["dedup_days"]))
        recent_brief = [{"topic_id": p["topic_id"], "topic_label": p.get("topic_label", ""),
                         "text": p["text"]} for p in recent[:120]]
        config_hash = self.content_config_hash()
        job = self.db.content_job(config_hash, now)
        if job and not self._project_checkpoint_valid(job["id"], self._job_news(job),
                                                     self.clock() if self.clock else now, stats):
            return
        if job and (reason := self.agent_evidence_reason(self._job_news(job), now)):
            self._retire_x_job(job["id"], reason, now, stats)
            job = None
        if (job and job["status"] != "collected"
                and not self._generation_checkpoint_fits(job["id"], job["payload"]["clusters"],
                    self.clock() if self.clock else now, publication_slots, stats)):
            return
        strategy = (self._strategy_snapshot(job["payload"]["content_strategy"])
                    if job and "content_strategy" in job["payload"] else self._load_strategy(now))
        # Freeze the exact mix with durable work. A retry never changes its
        # source selection because a later analytics snapshot arrived.
        # Balance uses actual publication time, separately from the dedup window.
        balance_history = self.db.rows(
            "SELECT * FROM posts WHERE (status='published' AND published_at>=?) OR "
            "(status IN ('ready','sending','uncertain','queued') AND generated_at>=?)",
            (iso(now - timedelta(days=7)), iso(now - timedelta(days=7))),
        )
        saved_context = job["payload"].get("writing_context") if job else None
        self.writing_context = (saved_context if valid_writing_context(saved_context, strategy["content_mix"]) else
                                weekly_writing_context(balance_history, now, strategy["content_mix"],
                                    platform_limit=getattr(self.publisher, "_x_character_limit", None),
                                    platform_verified=getattr(self.publisher, "_x_subscription_verified", False)))
        self.ai.writing_context = self.writing_context
        stats["writing_context"] = self.writing_context
        stats["writing_structure"] = structure_context(recent_brief)
        stats["content_strategy"] = {**strategy, "recent_classified_counts": self.writing_context["selection_counts"]}
        if job and job["status"] != "collected":
            stats["resumed_content_stage"] = job["status"]
            clusters = job["payload"]["clusters"]
            job_id = job["id"]
            expires_job = parse_date(job["expires_at"])
        else:
            news = (
                job["payload"]["news"]
                if job
                else self.fresh_candidates(now, trend_context, recent_brief, source_items=items,
                                          publication_slots=publication_slots, stats=stats)
            )
            excluded_ids = [item["id"] for item in news if news_blocked(item, self.cfg)]
            if excluded_ids:
                self.db.mark_evaluated(excluded_ids, now)
                self.db.event("editorial_news_rejected", "political/operator topic excluded", now, "info")
                stats["editorial_stored_rejections"] = len(excluded_ids)
            news = [item for item in news if item["id"] not in set(excluded_ids)]
            checked_now = self.clock() if self.clock else now
            if reason := self.agent_evidence_reason(news, checked_now):
                # A reader can fail after collection but before paid ranking.
                # Preserve withdrawn X input and let independent RSS proceed.
                if job:
                    self._retire_x_job(job["id"], reason, checked_now, stats)
                    job = None
                news = [item for item in news if not self._agent_news(item)]
                self.db.event("x_candidates_withdrawn", reason, checked_now, "info")
            fitting_news = self._generation_sources(news, checked_now, publication_slots, stats)
            if job and len(fitting_news) != len(news):
                # Start a new bounded input frame, preserving the collected
                # checkpoint rather than overwriting its source evidence.
                self.db.retire_content_job(job["id"], "discarded", checked_now)
                job = None
            news = fitting_news
            stats["project_supply"]["rank_input"] = sum(context_matches_news(item) for item in news)
            stats["fresh_candidates"] = len(news)
            stats["rank_input_by_source"] = {}
            for item in news:
                source_id = item["source_id"]
                stats["rank_input_by_source"][source_id] = stats["rank_input_by_source"].get(source_id, 0) + 1
            x_input = [item for item in news if item.get("x_context")]
            stats["x_originals_in_rank"] = len(x_input)
            stats["x_topics_in_rank"] = len({item["x_context"].get("hotspot_topic_id") for item in x_input
                                           if item["x_context"].get("hotspot_topic_id")})
            stats["watched_originals_in_rank"] = sum(bool(item["x_context"].get("watched_author")) for item in x_input)
            if not news:
                stats["editorial_outcome"] = "no_fresh_candidates"
                if job:
                    self.db.retire_content_job(job["id"], "complete", now)
                return
            job_id = job["id"] if job else str(uuid.uuid4())
            expires_job = min(
                self.news_expiry(n)
                for n in news
            )
            if not job:
                self.db.save_content_job(
                    job_id, config_hash, "collected", {"news": news, "content_strategy": strategy,
                        "writing_context": self.writing_context}, expires_job, now
                )
            else:
                stats["resumed_content_stage"] = "collected"
            stats["generation_stage"] = "rank"
            if not self._project_checkpoint_valid(job_id, news, self.clock() if self.clock else now, stats):
                return
            news_ids = {n["id"] for n in news}
            rejected_reasons, corroboration_pending = {}, set()

            def rejection(code, ids):
                # Fixed local codes only; never write AI explanations or source text
                # into the public Actions summary.
                rejected_reasons[code] = rejected_reasons.get(code, 0) + 1
                if code in ("secondary_evidence_unconfirmed", "evidence_incomplete"):
                    corroboration_pending.update(ids)

            ranked = self.ai.rank(news, recent_brief, now)
            stats["ranked_by_content_type"] = {kind: sum(c.get("content_type") == kind for c in ranked)
                                               for kind in CONTENT_TYPES}
            considered_ids = {
                item for group in ranked for item in group["news_ids"] if item in news_ids
            }
            eligible = eligible_clusters(
                ranked, news, self.cfg, recent, on_reject=rejection,
            )
            stats["ranked_topics"] = len(ranked)
            stats["rank_best_value_score"] = max((c["value_score"] for c in ranked), default=None)
            # The ranker may return just one weak secondary-media topic after
            # reading 25 items. Give as-yet-unranked firsthand sources ONE
            # bounded additional chance, never weaken primary/corroboration or
            # the independent publishing audit.
            if not eligible:
                fallback_news = [
                    n for n in news
                    if n["id"] not in considered_ids
                    and n["primary_source"]
                    and n["trust"] >= self.cfg["editorial"]["min_trust"]
                ][:6]
                fallback_news = self._generation_sources(fallback_news, self.clock() if self.clock else now,
                                                         publication_slots, stats)
                # Never pay twice for an identical ranking frame (e.g. a
                # single X original was already the only input). A smaller
                # focused primary-source subset is the only fallback.
                if fallback_news and len(fallback_news) < len(news):
                    if not self._project_checkpoint_valid(
                            job_id, fallback_news, self.clock() if self.clock else now, stats):
                        return
                    stats["fallback_rank_attempted"] = True
                    stats["fallback_candidates"] = len(fallback_news)
                    extra = self.ai.rank(fallback_news, recent_brief, now)
                    for kind in CONTENT_TYPES:
                        stats["ranked_by_content_type"][kind] += sum(c.get("content_type") == kind for c in extra)
                    stats["fallback_ranked_topics"] = len(extra)
                    stats["ranked_topics"] += len(extra)
                    stats["rank_best_value_score"] = max(
                        (c["value_score"] for c in ranked + extra), default=None)
                    considered_ids.update(
                        item for group in extra for item in group["news_ids"]
                        if item in news_ids
                    )
                    eligible = eligible_clusters(
                        extra, fallback_news, self.cfg, recent, on_reject=rejection,
                    )
            clusters = select_for_mix(eligible, limit, strategy["content_mix"], balance_history,
                                      window_posts=None, now=now, counts=self.writing_context["selection_counts"])
            stats["eligible_by_content_type"] = {kind: sum(c.get("content_type") == kind for c in eligible)
                                                 for kind in CONTENT_TYPES}
            fitting_clusters = self._generation_clusters(clusters, self.clock() if self.clock else now, publication_slots)
            stats["generation_slot_excluded_topics"] = len(clusters) - len(fitting_clusters)
            clusters = fitting_clusters
            # Only explicitly ranked, decisively rejected sources are retired.
            # Unranked sources were NOT individually judged by the model. A
            # single uncorroborated media story can gain a second independent
            # source next run, so keep it until ordinary freshness expiry.
            eligible_ids = {item for c in eligible for item in c["news_ids"]}
            slot_eligible_ids = {item["id"] for item in self._generation_sources(
                news, self.clock() if self.clock else now, publication_slots)}
            rejected_ids = [
                n["id"] for n in news
                if n["id"] in considered_ids
                and n["id"] in slot_eligible_ids
                and n["id"] not in eligible_ids
                and n["id"] not in corroboration_pending
            ]
            stats["ranked_news_items"] = len(considered_ids)
            stats["unranked_news_retained"] = len(news_ids - considered_ids)
            stats["corroboration_pending"] = len(
                (corroboration_pending - eligible_ids) & news_ids
            )
            stats["rejected_news_evaluated"] = len(rejected_ids)
            if rejected_reasons:
                stats["ranking_rejection_reasons"] = rejected_reasons
            expires_job = min(
                (
                    self.news_expiry(n)
                    for c in clusters
                    for n in c["news"]
                ),
                default=now,
            )
            # Persist selected work before marking any input processed.
            with self.db.transaction():
                if clusters:
                    self.db.save_content_job(
                        job_id, config_hash, "selected", {"clusters": clusters, "content_strategy": strategy,
                            "writing_context": self.writing_context},
                        expires_job, now
                    )
                else:
                    self.db.retire_content_job(job_id, "complete", now)
                self.db.mark_evaluated(rejected_ids, now)
        stats["selected_topics"] = len(clusters)
        stats["selected_by_content_type"] = {kind: sum(c.get("content_type") == kind for c in clusters)
                                             for kind in CONTENT_TYPES}
        stats["project_supply"]["ranked"] = stats.get("ranked_by_content_type", {}).get("project_intro")
        stats["project_supply"]["eligible"] = stats.get("eligible_by_content_type", {}).get("project_intro")
        stats["project_supply"]["selected"] = stats["selected_by_content_type"]["project_intro"]
        stats["x_selected_topics"] = len({item.get("x_context", {}).get("hotspot_topic_id")
                                         for cluster in clusters for item in cluster["news"]
                                         if item.get("x_context", {}).get("hotspot_topic_id")})
        if not clusters:
            stats["editorial_outcome"] = "no_eligible_topics"
            return
        checked_now = self.clock() if self.clock else now
        if not self._generation_checkpoint_fits(job_id, clusters, checked_now, publication_slots, stats):
            return
        if reason := self.agent_evidence_reason([item for cluster in clusters for item in cluster["news"]], checked_now):
            stats["editorial_outcome"] = "x_snapshot_invalidated"
            self._retire_x_job(job_id, reason, checked_now, stats)
            return
        if job and job["status"] == "drafted":
            drafts = job["payload"]["drafts"]
        else:
            stats["generation_stage"] = "compose"
            drafts = self.ai.compose(clusters, now, recent_brief)
            self.db.save_content_job(
                job_id,
                config_hash,
                "drafted",
                {"clusters": clusters, "drafts": drafts, "content_strategy": strategy,
                 "writing_context": self.writing_context},
                expires_job,
                now,
            )
        stats["generation_stage"] = "draft_check"
        stats["drafts_returned"] = len(drafts)
        by_key = {c["key"]: c for c in clusters}
        valid, seen = [], set()
        for draft in drafts:
            if draft["key"] not in by_key or draft["key"] in seen:
                _count_gate(stats, "draft_rejection_reasons", "invalid_or_duplicate_key")
                continue
            seen.add(draft["key"])
            cluster = by_key[draft["key"]]
            selected_type = cluster.get("content_type")
            # Selected work already reserved its editorial purpose in the mix.
            # A writer cannot replace that purpose after allocation. Untyped
            # historical checkpoints retain their ordinary replay behavior.
            if ("content_type" in cluster and selected_type not in CONTENT_TYPES
                    or "content_type" in draft and draft["content_type"] not in CONTENT_TYPES
                    or selected_type in CONTENT_TYPES and draft.get("content_type") != selected_type):
                _count_gate(stats, "draft_rejection_reasons", "content_type_mismatch")
                self.db.event("draft_rejected", "content_type_mismatch", now, "info")
                continue
            checked, reason = draft_check(
                draft,
                cluster,
                self.cfg,
                recent + valid,
            )
            if checked:
                cited_ids = {claim["source_id"] for claim in checked["claims"]}
                source_lines = {line.strip() for line in checked["text"].splitlines()}
                prepared = prepare_media_evidence(
                    [item for item in cluster["news"]
                     if item["id"] in cited_ids and item["url"] in source_lines],
                    self.cfg, self.clock() if self.clock else now,
                )
                prepared_news = {item["id"]: item for item in prepared["news"]}
                checked["cluster"] = {**cluster, "news": [
                    prepared_news.get(item["id"], item) for item in cluster["news"]]}
                checked["_media_evidence"] = prepared
                valid.append(checked)
            else:
                _count_gate(stats, "draft_rejection_reasons",
                            reason if reason in _DRAFT_REJECTION_CODES else "other")
                self.db.event("draft_rejected", reason, now, "info")
        stats["drafts_accepted"] = len(valid)
        if not valid:
            stats["editorial_outcome"] = "no_drafts_returned" if not drafts else "draft_checks_rejected"
            self.db.retire_content_job(job_id, "complete", now)
            self.db.mark_evaluated([item for c in clusters for item in c["news_ids"]], now)
            return
        checked_now = self.clock() if self.clock else now
        if not self._generation_checkpoint_fits(job_id, [draft["cluster"] for draft in valid],
                                              checked_now, publication_slots, stats):
            return
        if reason := self.agent_evidence_reason([item for cluster in clusters for item in cluster["news"]], checked_now):
            stats["editorial_outcome"] = "x_snapshot_invalidated"
            self._retire_x_job(job_id, reason, checked_now, stats)
            return
        stats["generation_stage"] = "audit"
        reviews = self.ai.audit(valid, recent_brief, now)
        if not self._generation_checkpoint_fits(job_id, [draft["cluster"] for draft in valid],
                                              self.clock() if self.clock else now, publication_slots, stats):
            return
        stats["generation_stage"] = "persist"
        stats["reviews_returned"] = len(reviews)
        indexed = {}
        for review in reviews:
            if review["key"] in indexed:
                # Duplicate review identifiers are a malformed output, not approval.
                indexed[review["key"]] = None
            else:
                indexed[review["key"]] = review
        approved = 0
        saved = 0
        for draft in valid:
            review = indexed.get(draft["key"])
            if not review_passes(review, self.cfg):
                _count_gate(stats, "audit_rejection_reasons",
                            _audit_rejection_code(review, self.cfg))
                self.db.event(
                    "audit_rejected",
                    (review or {}).get("reason", "missing/duplicate review"),
                    now,
                    "info",
                )
                continue
            approved += 1
            cluster = draft["cluster"]
            checked_now = self.clock() if self.clock else now
            if not self._project_checkpoint_valid(job_id, cluster["news"], checked_now, stats):
                return
            if reason := self.agent_evidence_reason(cluster["news"], checked_now):
                stats["editorial_outcome"] = "x_snapshot_invalidated"
                self._retire_x_job(job_id, reason, checked_now, stats)
                return
            expires = min(
                self.news_expiry(n)
                for n in cluster["news"]
            )
            evidence = {"policy_hash": self.policy_hash(), "claims": draft["claims"], "news": cluster["news"],
                        "content_strategy": strategy, "writing_version": WRITING_VERSION}
            prepared = draft["_media_evidence"]
            evidence["media_selection"] = prepared["media_selection"]
            media = prepared["media"]
            if media:
                evidence["media"] = media
            if "attachment_intent" in prepared:
                evidence["attachment_intent"] = prepared["attachment_intent"]
            evidence["content_category"] = category_metadata(
                draft.get("content_type", cluster.get("content_type")),
                publication_for({"text": draft["text"], "evidence_json": evidence}),
            )
            hotspot_ids = sorted({item["x_context"]["hotspot_topic_id"] for item in cluster["news"]
                                  if isinstance(item.get("x_context"), dict) and item["x_context"].get("hotspot_topic_id")})
            if hotspot_ids:
                evidence["hotspot_topic_ids"] = hotspot_ids
            p = {
                "id": str(uuid.uuid4()),
                "topic_id": cluster["topic_id"],
                "topic_label": cluster["label"],
                "text": draft["text"],
                "text_hash": digest(normalize(draft["text"])),
                "evidence_json": json.dumps(
                    evidence,
                    ensure_ascii=False,
                ),
                "quality_score": review["quality_score"],
                "value_score": cluster["value_score"],
                "generated_at": iso(now),
                "expires_at": iso(expires),
                "status": "ready",
                "run_id": run_id,
                "updated_at": iso(now),
                "news_ids": cluster["news_ids"],
            }
            if self.db.add_post(p, now):
                stats["generated"] += 1
                _count_gate(stats, "generated_by_content_type", evidence["content_category"]["content_type"])
                if media:
                    stats["posts_with_media"] = stats.get("posts_with_media", 0) + 1
                saved += 1
        stats["audit_approved"] = approved
        stats["editorial_outcome"] = (
            "generated" if saved else "post_not_saved" if approved else "audit_rejected"
        )
        with self.db.transaction():
            self.db.retire_content_job(job_id, "complete", now)
            self.db.mark_evaluated([item for c in clusters for item in c["news_ids"]], now)

    def ready_inventory(self, *, post_ids=None):
        """A ready row waits for its durable owner-approval receipt to complete."""
        rows = self.db.posts(['ready'])
        result = []
        for post in rows:
            evidence = json.loads(post['evidence_json'])
            if post_ids is not None and post['id'] not in post_ids:
                continue
            if post_ids is None and evidence.get('studio_publication'):
                # Exact-mode studio requests are consumed only by their own
                # central task, never by a later all-inventory run.
                continue
            approval = evidence.get('central_review')
            postbox = evidence.get('github_postbox')
            if postbox and postbox.get('command_task_id'):
                approval = postbox
            if approval:
                prefix = 'xcontrol.' if self.db.pg else ''
                task = self.db.one(f'SELECT status FROM {prefix}central_tasks WHERE id=?',
                                   (approval.get('command_task_id'),))
                if not task or task['status'] != 'succeeded':
                    continue
            result.append(post)
        return result

    def run(self, now, run_id=None, *, enabled=True, dry_run=False, manual_only=False, inventory_only=False,
            post_ids=None):
        if post_ids is not None:
            if (not inventory_only or dry_run or manual_only or not isinstance(post_ids, tuple)
                    or len(post_ids) != 1 or str(uuid.UUID(post_ids[0])) != post_ids[0]):
                raise ValueError('invalid_scoped_inventory')
        def inventory():
            return self.ready_inventory(post_ids=post_ids)
        stats = {
            "collected": 0,
            "generated": 0,
            "submitted": 0,
            "editorial_outcome": "not_attempted",
            "status": "starting",
            "dry_run": dry_run,
        }
        run_id = run_id or str(uuid.uuid4())
        from .central_runtime import control_enabled
        if control_enabled() and not inventory_only:
            return {**stats, 'status': 'legacy_worker_revoked'}
        with self.db.lock() as acquired:
            if not acquired:
                return {**stats, "status": "concurrent_run_skipped"}
            if not dry_run and not enabled:
                return {**stats, "status": "runtime_gate_disabled"}
            # Record read/reconciliation failures before contacting Buffer. A
            # separate attempt leaves the normal bucket and workflow-id claim
            # untouched: a paused preflight can resume in the same bucket, and a
            # duplicate workflow may still reconcile an uncertain submission.
            attempt_id = str(uuid.uuid4())
            active_run_id = attempt_id
            stats["preflight_attempt_id"] = attempt_id
            if not self.db.start_run(attempt_id, "preflight:" + attempt_id, now):
                raise RuntimeError("Could not persist preflight attempt")
            try:
                local = self.db.posts(["queued", "sending", "uncertain"])
                since = min(
                    [parse_date(p["generated_at"]) for p in local] + [now - timedelta(days=2)]
                ) - timedelta(days=1)
                snapshot = (
                    self.publisher.snapshot(now, since)
                    if not dry_run
                    else {"channel": {"isQueuePaused": False}, "queue": [], "posts": []}
                )
                if not dry_run:
                    for p in local:
                        evidence = json.loads(p["evidence_json"])
                        if blocked(p["text"] + " " + p["topic_label"], self.cfg) or any(
                            news_blocked(item, self.cfg) for item in evidence.get("news", [])
                        ):
                            self.halt("Previously submitted content violates current editorial exclusions; pause Buffer queue and inspect", now)
                    if snapshot["channel"].get("timezone") != self.cfg["schedule"]["timezone"]:
                        self.halt(
                            "Buffer channel timezone and configured schedule timezone differ",
                            now,
                        )
                    self.reconcile(snapshot, now)
                    from .manual_publication import allowed as manual_allowed, refresh_receipts
                    if manual_allowed():
                        refresh_receipts(self, now)
                if self.db.paused()["paused"] or snapshot["channel"]["isQueuePaused"]:
                    stats["status"] = "paused"
                    self.db.finish_run(attempt_id, "paused", now, stats)
                    return stats
                run_bucket = 'studio:' + post_ids[0] + ':' + run_id if post_ids else bucket_key(now, self.cfg)
                if not self.db.start_run(run_id, run_bucket, now):
                    stats["status"] = "duplicate_task_skipped"
                    self.db.finish_run(attempt_id, "duplicate_task_skipped", now, stats)
                    return stats
                active_run_id = run_id
                self.db.finish_run(attempt_id, "preflight_complete", now,
                                   {**stats, "status": "preflight_complete", "worker_run_id": run_id})
                if not inventory_only:
                    self.db.prune(now, self.cfg["retention"])
                for p in inventory():
                    reason = self.post_policy_reason(p, now)
                    if reason:
                        self.db.update_post(p["id"], now, status="expired", error=reason)
                        stats["editorial_ready_rejections"] = stats.get("editorial_ready_rejections", 0) + 1
                    elif parse_date(p["expires_at"]) <= now:
                        self.db.update_post(
                            p["id"],
                            now,
                            status="expired",
                            error="Evidence expired before submission",
                        )
                capacity = self.cfg["buffer"]["queue_capacity"] - len(snapshot["queue"])
                # Recently sent/manual posts also constrain spacing. Local history
                # covers records outside the provider snapshot; duplicates are harmless.
                existing = [
                    p.get("sentAt") if p.get("status") == "sent" else p.get("dueAt")
                    for p in snapshot["posts"]
                    if p.get("status") in ("scheduled", "sending", "sent")
                ]
                existing.extend(p.get("dueAt") for p in snapshot["queue"])
                existing.extend(
                    p.get("published_at") if p["status"] == "published" else p.get("due_at")
                    for p in self.db.posts(["queued", "published", "sending", "uncertain"])
                )
                slots = slots_between(now, self.cfg, [s for s in existing if s])
                day_counts = counts_by_day(self.db, snapshot["posts"], self.cfg)
                tz = ZoneInfo(self.cfg["schedule"]["timezone"])
                usable = []
                limits = {}
                days = {}
                for due in slots:
                    days.setdefault(str(due.astimezone(tz).date()), due)
                if (not dry_run and len(days) > 1
                        and self.cfg["buffer"].get("batch_snapshot_reads") is True
                        and hasattr(self.publisher, "daily_limits_batch")):
                    limits = self.publisher.daily_limits_batch(days, now)
                for due in slots:
                    day = str(due.astimezone(tz).date())
                    if day not in limits and not dry_run:
                        limits[day] = self.publisher.daily_limits(due, now)
                    provider = limits.get(day, {})
                    provider_used = provider.get("scheduled", 0) + provider.get("sent", 0)
                    used = max(day_counts.get(day, 0), provider_used)
                    target = min(
                        self.cfg["schedule"]["daily_target"],
                        (provider["limit"] if provider.get("limit") is not None else 1_000_000),
                    )
                    if not provider.get("isAtLimit") and used < target:
                        usable.append(due)
                        day_counts[day] = used + 1
                        # Update per-day provider planning count for successive slots.
                        provider["scheduled"] = provider.get("scheduled", 0) + 1
                quota = max(0, min(capacity, len(usable), self.cfg["schedule"]["max_per_run"]))
                stats["queue_size"] = len(snapshot["queue"])
                stats["available_slots"] = len(usable)
                ready = ([p for p in inventory() if p.get("review_mode") in {"owner_manual", "github_postbox"}]
                             if manual_only else inventory())
                # Old ready content should not block fresh generation if it cannot
                # survive even the first available publication slot.
                if usable:
                    for p in ready:
                        if parse_date(p["expires_at"]) <= usable[0]:
                            self.db.update_post(
                                p["id"],
                                now,
                                status="expired",
                                error="Evidence expires before earliest available slot",
                            )
                    ready = ([p for p in inventory() if p.get("review_mode") in {"owner_manual", "github_postbox"}]
                             if manual_only else inventory())
                if not inventory_only:
                    try:
                        # Optional owner-submitted originals enter the same ready
                        # inventory under this existing lock, quota and schedule.
                        # The feature is off unless explicitly enabled on the host.
                        from .content_workbench import worker_bridge
                        try:
                            stats["content_workbench"] = worker_bridge(
                                self, self.clock() if self.clock else now, run_id,
                                publication_slots=tuple(usable[len(ready):quota]),
                            ) if not dry_run else {"status": "dry_run_disabled", "ai_calls": 0, "ready_created": 0}
                        except Exception:
                            # Do not leak database/provider detail or weaken the
                            # original publisher because an optional schema is absent.
                            stats["content_workbench"] = {"status": "unavailable", "ai_calls": None,
                                                          "ready_created": None}
                        stats["generated"] += stats["content_workbench"].get("ready_created") or 0
                        ready = ([p for p in inventory() if p.get("review_mode") in {"owner_manual", "github_postbox"}]
                                 if manual_only else inventory())
                        from .manual_publication import bridge as manual_bridge
                        stats['manual_publication'] = manual_bridge(
                            self, self.clock() if self.clock else now, run_id,
                            publication_slots=tuple(usable[len(ready):quota]),
                        ) if not dry_run else {'status': 'dry_run_disabled', 'ai_calls': 0, 'ready_created': 0}
                        stats['generated'] += stats['manual_publication']['ready_created']
                        ready = ([p for p in inventory() if p.get("review_mode") in {"owner_manual", "github_postbox"}]
                                 if manual_only else inventory())
                        # Existing approved inventory reserves the first slots.
                        # Keep the longstanding four-argument generate call so
                        # operator/test overrides retain their compatibility.
                        self._generation_slots = tuple(usable[len(ready):quota])
                        checked_now = self.clock() if self.clock else now
                        missed = sum(due < checked_now + timedelta(minutes=self.cfg["schedule"]["lead_minutes"])
                                     for due in self._generation_slots)
                        if missed:
                            stats["missed_slots"] = stats.get("missed_slots", 0) + missed
                        if not manual_only:
                            self.generate(now, run_id, max(0, quota - len(ready)), stats)
                    except BudgetExceeded:
                        stats["ai_budget_limited"] = True
                        stats["editorial_outcome"] = "ai_budget_limited"
                    except ContentResponseError:
                        self.db.content_failure(now)
                        self._defer_generation(stats, "invalid_model_output", "model_output_deferred", now)
                    except RemoteError as ex:
                        stats["generation_error_code"] = _generation_error_code(ex)
                        if ex.status in (400, 401, 403, 404):
                            stats["editorial_outcome"] = "configuration_or_credentials_rejected"
                            self.halt("OpenAI rejected configuration or credentials", now)
                        else:
                            self._defer_generation(stats, _generation_error_code(ex), "generation_deferred", now)
                    finally:
                        self._generation_slots = None
                ready = inventory()
                if manual_only:
                    ready = [p for p in ready if p.get('review_mode') in {'owner_manual', 'github_postbox'}]
                for post, due in zip(sorted(ready, key=lambda p: p["expires_at"])[:quota], usable):
                    current = self.clock() if self.clock else now
                    reason = self.post_policy_reason(post, current)
                    if reason:
                        self.db.update_post(post["id"], current, status="expired", error=reason)
                        continue
                    if due < current + timedelta(minutes=self.cfg["schedule"]["lead_minutes"]):
                        stats["missed_slots"] = stats.get("missed_slots", 0) + 1
                        continue
                    if parse_date(post["expires_at"]) <= due:
                        self.db.update_post(
                            post["id"],
                            current,
                            status="expired",
                            error="Evidence expires before planned publication",
                        )
                        continue
                    submission = pin_publication(post)
                    publication = publication_for(submission)
                    if dry_run:
                        stats.setdefault("preview", []).append(
                            {
                                "text": publication["text"],
                                "quote_url": publication["quote_url"],
                                "due_at": iso(due),
                                "quality": post["quality_score"],
                                "media": [] if publication["quote_id"] else
                                json.loads(post["evidence_json"]).get("media", []),
                            }
                        )
                        continue
                    # Reload pause flag before every side-effecting operation.
                    if self.db.paused()["paused"]:
                        break
                    # Check long-post entitlement before claiming a submission:
                    # a read-only capability failure cannot create an unknown post.
                    if hasattr(self.publisher, "ensure_platform_length"):
                        try:
                            self.publisher.ensure_platform_length(publication["text"], current)
                        except PlatformLengthRejected as error:
                            self.db.update_post(post["id"], current, error=error.safe_message)
                            stats["platform_length_blocked"] = stats.get("platform_length_blocked", 0) + 1
                            continue
                    current = self.clock() if self.clock else current
                    reason = self.post_policy_reason(post, current)
                    if reason:
                        self.db.update_post(post["id"], current, status="expired", error=reason)
                        continue
                    try:
                        require_new_submission(self.db, current, submission_context=getattr(self.publisher, 'central_submission_context', None),
                                               mutation_kind=getattr(self.publisher, 'central_mutation_kind', 'publish_inventory'))
                    except CentralSubmissionBlocked as error:
                        stats["central_control_reason"] = error.reason
                        stats["status"] = "central_control_blocked"
                        break
                    if not self.db.claim(post["id"], due, current, publication=publication):
                        continue
                    try:
                        remote = self.publisher.create(submission, due, current)
                        media_status = remote.get("_media_delivery")
                        if media_status in ("attached", "text_fallback"):
                            self.db.record_media_delivery(post["id"], current, media_status)
                            field = "media_submitted" if media_status == "attached" else "media_text_fallbacks"
                            stats[field] = stats.get(field, 0) + 1
                        self.apply_remote({**post, "due_at": iso(due)}, remote, current)
                        if self.db.paused()["paused"]:
                            break
                        stats["submitted"] += 1
                        if publication["quote_id"]:
                            stats["quoted_posts_submitted"] = stats.get("quoted_posts_submitted", 0) + 1
                    except CentralSubmissionBlocked as error:
                        # A final central check (including media fallback) refused
                        # HTTP. This is a known local stop, not an unknown delivery.
                        self.db.update_post(post["id"], current, status="ready", due_at=None,
                                            submitted_at=None, error=error.safe_message)
                        stats["central_control_reason"] = error.reason
                        stats["status"] = "central_control_blocked"
                        break
                    except (QueueFull, BudgetExceeded):
                        # Provider definitively rejected, or local gate prevented sending.
                        self.db.update_post(
                            post["id"],
                            current,
                            status="ready",
                            due_at=None,
                            submitted_at=None,
                            error="Queue full or rate budget exhausted; retry next run",
                        )
                        stats["status"] = "capacity_or_budget_limited"
                        break
                    except PlatformLengthRejected as error:
                        self.db.update_post(post["id"], current, status="ready", due_at=None,
                                            submitted_at=None, error=error.safe_message)
                        stats["platform_length_blocked"] = stats.get("platform_length_blocked", 0) + 1
                        continue
                    except DefinitiveRejection:
                        self.db.update_post(
                            post["id"],
                            current,
                            status="failed",
                            error="Buffer definitive rejection",
                        )
                        self.halt(
                            "Buffer rejected a post; inspect credentials/channel/content",
                            current,
                        )
                        break
                    except AmbiguousDelivery:
                        self.db.update_post(
                            post["id"],
                            current,
                            status="uncertain",
                            error="Outcome unknown; NEVER auto resend",
                        )
                        self.halt(
                            "Buffer submission result unknown; reconcile before continuing",
                            current,
                        )
                        break
                if self.db.paused()["paused"]:
                    stats["status"] = "paused"
                elif stats.get("central_control_reason"):
                    stats["status"] = "central_control_blocked"
                elif stats.get("generation_deferred"):
                    # Still submit independently approved inventory above, but never
                    # report an interrupted generation as a successful refill.
                    stats["status"] = "deferred"
                elif stats["status"] == "starting":
                    stats["status"] = "dry_run_complete" if dry_run else "complete"
                if not dry_run and self.feedback_loader is not None and not self.db.paused()["paused"]:
                    try:
                        stats["performance_sync"] = self.feedback_loader(self.clock() if self.clock else now)
                    except Exception:
                        stats["performance_sync"] = {"status": "unavailable", "publications": 0}
                if not dry_run:
                    from .manual_publication import allowed as manual_allowed, refresh_receipts
                    if manual_allowed():
                        refresh_receipts(self, self.clock() if self.clock else now)
                self.db.finish_run(
                    run_id, stats["status"], self.clock() if self.clock else now, stats
                )
                return stats
            except (BudgetExceeded, RemoteError) as ex:
                # Read/transient failures stop this run; next run may retry reads safely.
                stats["status"] = "deferred"
                error = safe_error(ex)
                if active_run_id == attempt_id:
                    code = "budget_limited" if isinstance(ex, BudgetExceeded) else _generation_error_code(ex)
                    stats["preflight_error_code"] = code
                    error = type(ex).__name__ + ": " + code
                self.db.finish_run(active_run_id, "deferred", now, stats, error)
                self.db.event("run_deferred", error, now)
                return stats
            except Exception as ex:
                # Also covers post-submit DB failure: the durable 'sending' row is reconciled next run.
                stats["status"] = "failed"
                # Persist the failure before alert delivery, which can itself fail.
                self.db.finish_run(active_run_id, "failed", now, stats, safe_error(ex))
                self.halt("Serious run error: " + safe_error(ex), now)
                raise
