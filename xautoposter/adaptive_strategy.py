"""Deterministic, sample-gated content allocation; no AI, network or writes.

Every compared post uses the same provider and mature observation window. Three
post-attributed outcomes are mandatory: replies, profile clicks and follows.
Account-level follower changes are never read. Missing outcomes stay unknown.

For allocation (not the displayed raw rates), each category's per-post rates are
symmetrically winsorized at 10%, then weighted by at most 1,000 impressions per
post. A common, equal-category prior shrinks the resulting rates. Normalization
against that prior makes the three differently scaled outcomes comparable. This
is a conservative descriptive allocation rule, not a causal/significance test.

Callers persist the complete returned decision and supply it as ``previous``.
An incompatible account, provider, window or options freezes that state; it must
never be silently treated as a new account or a fresh weekly allowance.
"""

from __future__ import annotations

import copy
from datetime import timedelta
import math
from statistics import median
from zoneinfo import ZoneInfo

from .analytics import AnalyticsError, dated, digest, identifier, packed, stamp
from .content_categories import (
    BASELINE_MIX, CATEGORY_VERSION, CONTENT_TYPES, LEGACY_CONTENT_TYPES, legacy_format_basis,
)


CONVERSION_METRICS = ("replies", "profile_clicks", "attributed_follows")
DEFAULT_OPTIONS = {
    "checkpoint_hours": 72,
    "period_days": 28,
    "snapshot_tolerance_hours": 24,
    "min_posts_per_category": 20,
    "min_publication_days": 7,
    "min_impressions_per_category": 5000,
    "min_impressions_per_post": 100,
    "metric_weights": {"replies": 30, "profile_clicks": 30, "attributed_follows": 40},
    "exposure_cap": 1000,
    "trim_fraction": 0.1,
    "prior_exposure": 2000,
    "min_share": 10,
    "max_share": 40,
    "max_change": 5,
    "adjustment_interval_days": 7,
    "min_new_posts_per_category": 5,
    "minimum_score_lift": 0.1,
}
_PROVIDERS = ("buffer", "x_official", "csv")
_TRANSITION_REASON = "project_intro_baseline_v2_quote_is_publication_format"
_SCOPE_KEYS = {"account_id", "provider", "checkpoint_hours", "period_days",
               "snapshot_tolerance_hours", "options_hash"}
_HEX = frozenset("0123456789abcdef")
_MAX_ROWS = 10000


def _fail(code):
    raise AnalyticsError("adaptive_" + code)


def _integer(value, low, high):
    return type(value) is int and low <= value <= high


def _hex(value):
    return isinstance(value, str) and len(value) == 64 and set(value) <= _HEX


def _post_id(value):
    if not isinstance(value, str) or not value or len(value) > 128 or any(ord(c) < 32 for c in value):
        _fail("invalid_post_id")
    return value


def validate_options(raw=None):
    """Merge known options; overrides may strengthen, not remove, sample gates."""
    if raw is not None and (not isinstance(raw, dict) or set(raw) - set(DEFAULT_OPTIONS)):
        _fail("invalid_options")
    result = copy.deepcopy(DEFAULT_OPTIONS)
    if raw:
        result.update(copy.deepcopy(raw))
    bounds = {
        "period_days": (28, 90), "snapshot_tolerance_hours": (0, 24),
        "min_posts_per_category": (20, 1000), "min_publication_days": (7, 90),
        "min_impressions_per_category": (5000, 10**9),
        "min_impressions_per_post": (100, 100000), "exposure_cap": (100, 100000),
        "prior_exposure": (2000, 1000000), "min_share": (10, 20),
        "max_share": (20, 40), "max_change": (1, 5),
        "adjustment_interval_days": (7, 90), "min_new_posts_per_category": (5, 1000),
    }
    if any(not _integer(result[key], *bound) for key, bound in bounds.items()):
        _fail("invalid_options")
    if type(result["checkpoint_hours"]) is not int or result["checkpoint_hours"] not in (72, 168):
        _fail("invalid_options")
    for key, low, high in (("trim_fraction", 0.1, 0.25), ("minimum_score_lift", 0.1, 1.0)):
        value = result[key]
        if type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high:
            _fail("invalid_options")
        result[key] = float(value)
    weights = result["metric_weights"]
    if (not isinstance(weights, dict) or set(weights) != set(CONVERSION_METRICS)
            or any(not _integer(value, 1, 98) for value in weights.values())
            or sum(weights.values()) != 100):
        _fail("invalid_metric_weights")
    if (result["min_publication_days"] > result["period_days"]
            or result["min_publication_days"] > result["min_posts_per_category"]
            or result["exposure_cap"] < result["min_impressions_per_post"]
            or result["min_new_posts_per_category"] > result["min_posts_per_category"]):
        _fail("invalid_options")
    return result


def _mix(value, options, *, categories=CONTENT_TYPES):
    if (not isinstance(value, dict) or set(value) != set(categories)
            or any(not _integer(v, options["min_share"], options["max_share"])
                   for v in value.values()) or sum(value.values()) != 100):
        _fail("invalid_previous_mix")
    return {key: value[key] for key in categories}


def _baseline_mix(options):
    # Stronger old options may have allowed only 20% each. Do not silently
    # loosen them or persist a new baseline that cannot pass the next read.
    try:
        return _mix(BASELINE_MIX, options)
    except AnalyticsError:
        _fail("baseline_outside_option_bounds")


def _identity(result):
    # Rendering/evaluation time and status do not create a new allocation ID.
    identity = {key: result[key] for key in
                ("version", "scope", "options", "content_mix", "evidence_hash", "state")}
    if result["version"] == CATEGORY_VERSION:
        identity["taxonomy_transition"] = result.get("taxonomy_transition")
    return digest(packed(identity))


def _category_empty(label):
    return {
        "label": label, "sample_count": 0, "eligible_sample_count": 0,
        "comparable_count": 0, "publication_days": 0, "total_impressions": 0,
        "median_impressions": None, "effective_impressions": 0,
        "metric_sample_counts": dict.fromkeys(CONVERSION_METRICS, 0),
        "metric_coverage": {key: {"known_posts": 0, "eligible_posts": 0, "fraction": None}
                            for key in CONVERSION_METRICS},
        "per_1000": dict.fromkeys(CONVERSION_METRICS),
        "robust_per_1000": dict.fromkeys(CONVERSION_METRICS),
        "shrunk_per_1000": dict.fromkeys(CONVERSION_METRICS),
        "winsor_bounds": dict.fromkeys(CONVERSION_METRICS),
        "score": None, "new_sample_count": 0, "confidence": "insufficient",
        "reasons": ["insufficient_samples"], "post_ids": [],
    }


def baseline(now, status="collecting", *, options=None):
    """The requested editorial baseline; no observed performance is implied."""
    if not isinstance(status, str) or not status or len(status) > 64:
        _fail("invalid_status")
    options = validate_options(options)
    result = {
        "version": CATEGORY_VERSION, "content_mix": _baseline_mix(options),
        "taxonomy_transition": None,
        "status": status, "evaluated_at": stamp(dated(now)), "last_adjusted_at": None,
        "evidence_hash": None, "previous_id": None, "scope": None,
        "options": options, "categories": [_category_empty(key) for key in CONTENT_TYPES],
        "prior_per_1000": dict.fromkeys(CONVERSION_METRICS),
        "reasons": ["no_measured_evidence"], "excluded_counts": {},
        "exploration_floor_percent": len(CONTENT_TYPES) * options["min_share"],
        "state": {"scope": None, "last_adjusted_at": None,
                  "last_adjusted_evidence_hash": None, "post_ids_at_last_adjustment": []},
    }
    result["id"] = _identity(result)
    return result


def _previous(raw, now):
    if raw is None:
        return None
    try:
        if (not isinstance(raw, dict) or type(raw["version"]) is not int
                or raw["version"] not in (1, CATEGORY_VERSION) or not _hex(raw["id"])):
            _fail("invalid_previous")
        options = validate_options(raw["options"])
        if options != raw["options"] or dated(raw["evaluated_at"]) > now:
            _fail("invalid_previous")
        legacy = raw["version"] == 1
        types = LEGACY_CONTENT_TYPES if legacy else CONTENT_TYPES
        _mix(raw["content_mix"], options, categories=types)
        transition = raw.get("taxonomy_transition")
        if legacy and transition is not None:
            _fail("invalid_taxonomy_transition")
        if transition is not None:
            if (not isinstance(transition, dict) or set(transition) != {
                    "from_id", "from_version", "to_version", "from_mix", "reason", "transitioned_at"}
                    or type(transition["from_version"]) is not int or transition["from_version"] != 1
                    or type(transition["to_version"]) is not int or transition["to_version"] != CATEGORY_VERSION
                    or not _hex(transition["from_id"]) or transition["reason"] != _TRANSITION_REASON
                    or dated(transition["transitioned_at"]) > dated(raw["evaluated_at"])):
                _fail("invalid_taxonomy_transition")
            _mix(transition["from_mix"], options, categories=LEGACY_CONTENT_TYPES)
        scope, state = raw["scope"], raw["state"]
        if not isinstance(state, dict) or set(state) != {
                "scope", "last_adjusted_at", "last_adjusted_evidence_hash", "post_ids_at_last_adjustment"}:
            _fail("invalid_previous")
        if scope is not None:
            if (not isinstance(scope, dict) or set(scope) != _SCOPE_KEYS
                    or scope["provider"] not in _PROVIDERS
                    or scope["options_hash"] != digest(packed(options))
                    or any(scope[key] != options[key] for key in
                           ("checkpoint_hours", "period_days", "snapshot_tolerance_hours"))):
                _fail("invalid_previous_scope")
            identifier(scope["account_id"])
        if state["scope"] != scope or state["last_adjusted_at"] != raw["last_adjusted_at"]:
            _fail("invalid_previous")
        ids = state["post_ids_at_last_adjustment"]
        if not isinstance(ids, list) or len(ids) > _MAX_ROWS or len(set(ids)) != len(ids):
            _fail("invalid_previous")
        for value in ids:
            _post_id(value)
        at = raw["last_adjusted_at"]
        if at is None:
            if ids or state["last_adjusted_evidence_hash"] is not None:
                _fail("invalid_previous")
        elif (scope is None or dated(at) > dated(raw["evaluated_at"])
              or not _hex(state["last_adjusted_evidence_hash"])):
            _fail("invalid_previous")
        if raw["evidence_hash"] is not None and not _hex(raw["evidence_hash"]):
            _fail("invalid_previous")
        unbound_mix = dict.fromkeys(LEGACY_CONTENT_TYPES, 20) if legacy else BASELINE_MIX
        if scope is None and (raw["evidence_hash"] is not None or raw["content_mix"] != unbound_mix):
            _fail("invalid_previous")
        if raw["id"] != _identity(raw):
            _fail("invalid_previous_identity")
        return copy.deepcopy(raw)
    except AnalyticsError:
        raise
    except (KeyError, TypeError, ValueError, OverflowError):
        _fail("invalid_previous")


def validate_decision(raw, now):
    """Validate durable state even when a caller serves a cached allocation."""
    if raw is None:
        _fail("saved_decision_required")
    return _previous(raw, dated(now))


def _report(report, now, options):
    if not isinstance(report, dict):
        _fail("invalid_report")
    try:
        account = identifier(report["account_id"])
        provider = report["provider"]
        observed = dated(report["observed_at"])
        if provider not in _PROVIDERS or observed > now:
            _fail("invalid_report_scope")
        scope = {"account_id": account, "provider": provider,
                 "options_hash": digest(packed(options))}
        for key in ("checkpoint_hours", "period_days", "snapshot_tolerance_hours"):
            value = report[key]
            if type(value) is not int:
                _fail("invalid_report_scope")
            scope[key] = value
        if (scope["checkpoint_hours"] not in (24, 72, 168)
                or not 7 <= scope["period_days"] <= 90
                or not 0 <= scope["snapshot_tolerance_hours"] <= 24):
            _fail("invalid_report_scope")
        rankings = report["rankings"]
        if not isinstance(rankings, list) or len(rankings) > _MAX_ROWS:
            _fail("invalid_report_rows")
        rows, by_id, by_x_id, excluded = [], {}, {}, {}

        def exclude(reason):
            excluded[reason] = excluded.get(reason, 0) + 1

        for raw in rankings:
            if not isinstance(raw, dict):
                _fail("invalid_post")
            post_id = _post_id(raw["post_id"])
            if raw.get("provider", provider) != provider or raw.get("account_id", account) != account:
                _fail("mixed_post_scope")
            label = raw["content_type"]
            if not isinstance(label, str) or not label or len(label) > 64:
                _fail("invalid_category")
            label_basis = raw.get("label_basis")
            if label_basis is not None and (
                    not isinstance(label_basis, str) or not label_basis or len(label_basis) > 128):
                _fail("invalid_category_basis")
            published, source, captured = (dated(raw[key]) for key in
                                           ("published_at", "source_updated_at", "observed_at"))
            if source < published or source > captured or captured > observed:
                _fail("invalid_post_time")
            raw_metrics = raw["metrics"]
            if not isinstance(raw_metrics, dict):
                _fail("invalid_metrics")
            metrics = {key: raw_metrics.get(key) for key in ("impressions", *CONVERSION_METRICS)}
            for value in metrics.values():
                if value is not None and not _integer(value, 0, 2**53 - 1):
                    _fail("invalid_metrics")
            xid = raw.get("x_id")
            if xid is not None:
                identifier(xid)
            row = {"post_id": post_id, "x_id": xid, "content_type": label, "label_basis": label_basis,
                   "published_at": stamp(published), "source_updated_at": stamp(source),
                   "metrics": metrics}
            if post_id in by_id:
                if by_id[post_id] != row:
                    _fail("duplicate_post_conflict")
                exclude("duplicate_post")
                continue
            by_id[post_id] = row
            if xid is not None:
                if xid in by_x_id:
                    _fail("duplicate_x_identity")
                by_x_id[xid] = post_id
            if label not in CONTENT_TYPES:
                exclude("legacy_or_unknown_category")
                continue
            # A legacy format heuristic cannot establish any semantic purpose.
            if legacy_format_basis(label_basis):
                exclude("legacy_format_category")
                continue
            if published < observed - timedelta(days=scope["period_days"]):
                exclude("outside_report_window")
                continue
            age = (source - published).total_seconds() / 3600
            if not scope["checkpoint_hours"] <= age <= scope["checkpoint_hours"] + scope["snapshot_tolerance_hours"]:
                exclude("checkpoint_age_mismatch")
                continue
            rows.append(row)
        rows.sort(key=lambda row: row["post_id"])
        return scope, observed, rows, excluded
    except AnalyticsError:
        raise
    except (KeyError, TypeError, ValueError, OverflowError):
        _fail("invalid_report")


def _summaries(rows, options, previous):
    seen = set(previous["state"]["post_ids_at_last_adjustment"]) if previous else set()
    categories, complete_by_type = [], {}
    for label in CONTENT_TYPES:
        group = [row for row in rows if row["content_type"] == label]
        enough_exposure = [row for row in group
                           if (row["metrics"]["impressions"] or 0) >= options["min_impressions_per_post"]]
        complete = [row for row in enough_exposure
                    if all(row["metrics"][key] is not None for key in CONVERSION_METRICS)]
        complete_by_type[label] = complete
        result = _category_empty(label)
        result.update(sample_count=len(group), eligible_sample_count=len(enough_exposure),
                      comparable_count=len(complete), total_impressions=sum(row["metrics"]["impressions"] for row in complete),
                      publication_days=len({dated(row["published_at"]).astimezone(ZoneInfo("Asia/Shanghai")).date()
                                            for row in complete}),
                      new_sample_count=sum(row["post_id"] not in seen for row in complete),
                      post_ids=[row["post_id"] for row in complete], reasons=[])
        if complete:
            result["median_impressions"] = median(row["metrics"]["impressions"] for row in complete)
            result["effective_impressions"] = sum(min(row["metrics"]["impressions"], options["exposure_cap"])
                                                  for row in complete)
        for metric in CONVERSION_METRICS:
            known = [row for row in enough_exposure if row["metrics"][metric] is not None]
            result["metric_sample_counts"][metric] = len(known)
            result["metric_coverage"][metric] = {
                "known_posts": len(known), "eligible_posts": len(enough_exposure),
                "fraction": round(len(known) / len(enough_exposure), 6) if enough_exposure else None,
            }
            raw_known = [row for row in group if row["metrics"]["impressions"] and row["metrics"][metric] is not None]
            exposure = sum(row["metrics"]["impressions"] for row in raw_known)
            if exposure:
                result["per_1000"][metric] = round(sum(row["metrics"][metric] for row in raw_known) * 1000 / exposure, 6)
            if len(known) < len(enough_exposure):
                result["reasons"].append("missing_metric:" + metric)
            if complete:
                rates = [row["metrics"][metric] * 1000 / row["metrics"]["impressions"] for row in complete]
                ordered = sorted(rates)
                trim = int(len(ordered) * options["trim_fraction"])
                low, high = ordered[trim], ordered[len(ordered) - trim - 1]
                weighted = sum(min(row["metrics"]["impressions"], options["exposure_cap"]) * min(high, max(low, rate))
                               for row, rate in zip(complete, rates))
                result["robust_per_1000"][metric] = weighted / result["effective_impressions"]
                result["winsor_bounds"][metric] = [round(low, 6), round(high, 6)]
        for condition, reason in (
            (len(complete) < options["min_posts_per_category"], "insufficient_samples"),
            (result["publication_days"] < options["min_publication_days"], "insufficient_publication_days"),
            (result["total_impressions"] < options["min_impressions_per_category"], "insufficient_impressions"),
        ):
            if condition:
                result["reasons"].append(reason)
        if not result["reasons"]:
            result["confidence"] = "descriptive_only"
        categories.append(result)
    return categories, complete_by_type


def _scores(categories, options):
    prior = {metric: sum(row["robust_per_1000"][metric] for row in categories) / len(categories)
             for metric in CONVERSION_METRICS}
    for row in categories:
        exposure, shrink = row["effective_impressions"], options["prior_exposure"]
        score = 0
        for metric in CONVERSION_METRICS:
            rate = (exposure * row["robust_per_1000"][metric] + shrink * prior[metric]) / (exposure + shrink)
            row["shrunk_per_1000"][metric] = rate
            relative = min(3.0, rate / prior[metric]) if prior[metric] else 1.0
            score += options["metric_weights"][metric] * relative / 100
        row["score"] = score
    return prior


def _allocate(categories, current, options):
    """Project relative scores onto the bounded 100% simplex, then round fairly."""
    scores = {row["label"]: max(row["score"], 1e-12) for row in categories}
    lower = {key: max(options["min_share"], current[key] - options["max_change"]) for key in CONTENT_TYPES}
    upper = {key: min(options["max_share"], current[key] + options["max_change"]) for key in CONTENT_TYPES}

    def shares(scale):
        return {key: max(lower[key], min(upper[key], scale * scores[key])) for key in CONTENT_TYPES}

    low, high = 0.0, 100 / min(scores.values())
    for _ in range(100):
        scale = (low + high) / 2
        if sum(shares(scale).values()) < 100:
            low = scale
        else:
            high = scale
    desired = shares((low + high) / 2)
    result = {key: min(upper[key], max(lower[key], math.floor(desired[key] + 1e-10))) for key in CONTENT_TYPES}
    order = sorted(CONTENT_TYPES, key=lambda key: (-(desired[key] - result[key]), CONTENT_TYPES.index(key)))
    for key in order:
        if sum(result.values()) == 100:
            break
        if result[key] < upper[key]:
            result[key] += 1
    if sum(result.values()) != 100:
        _fail("allocation_invariant")
    return result


def evaluate(report, now, *, previous=None, options=None):
    """Return a bounded, reviewable decision from frozen analytics evidence."""
    now = dated(now)
    options = validate_options(options)
    previous = _previous(previous, now)
    scope, report_time, rows, excluded = _report(report, now, options)
    evidence_hash = digest(packed({"scope": scope, "posts": rows}))
    categories, complete = _summaries(rows, options, previous)
    current = copy.deepcopy(previous) if previous else baseline(now, options=options)
    expected_window = all(scope[key] == options[key] for key in
                          ("checkpoint_hours", "period_days", "snapshot_tolerance_hours"))
    incompatible = previous and previous["scope"] is not None and previous["scope"] != scope
    if incompatible or not expected_window:
        # Preserve the prior's scope, option limits and last adjustment cohort.
        # The requested scope is diagnostic, never a replacement state.
        current.update(status="scope_mismatch", evaluated_at=stamp(now),
                       requested_scope=scope, requested_options=options,
                       requested_evidence_hash=evidence_hash, categories=categories,
                       excluded_counts=excluded, reasons=["scope_mismatch_requires_explicit_reset"])
        return current
    for key in ("requested_scope", "requested_options", "requested_evidence_hash"):
        current.pop(key, None)
    current.update(scope=scope, options=options, evaluated_at=stamp(now), evidence_hash=evidence_hash,
                   categories=categories, excluded_counts=excluded, reasons=[],
                   prior_per_1000=dict.fromkeys(CONVERSION_METRICS))
    current["state"]["scope"] = scope
    current["previous_id"] = previous["id"] if previous else None
    current["exploration_floor_percent"] = len(CONTENT_TYPES) * options["min_share"]
    ready = all(not row["reasons"] for row in categories)
    if ready:
        current["prior_per_1000"] = _scores(categories, options)
    if previous and previous["version"] == 1:
        # This is the explicitly requested taxonomy change, not a measured
        # performance adjustment. Preserve the last allowance and cohort; the
        # first persisted v2 evaluation must never also call _allocate.
        current.update(
            version=CATEGORY_VERSION, content_mix=_baseline_mix(options), status="taxonomy_changed",
            reasons=["taxonomy_transition_requires_new_category_evidence"],
            taxonomy_transition={
                "from_id": previous["id"], "from_version": 1, "to_version": CATEGORY_VERSION,
                "from_mix": copy.deepcopy(previous["content_mix"]), "reason": _TRANSITION_REASON,
                "transitioned_at": stamp(now),
            },
        )
    elif now - report_time > timedelta(hours=24):
        current["status"], current["reasons"] = "stale_report", ["report_older_than_24_hours"]
    elif not ready:
        current["status"], current["reasons"] = "collecting", ["category_gates_incomplete"]
    elif previous and evidence_hash == (previous["state"]["last_adjusted_evidence_hash"] or previous["evidence_hash"]):
        current["status"], current["reasons"] = "unchanged_evidence", ["evidence_already_evaluated"]
    elif current["last_adjusted_at"] and now < dated(current["last_adjusted_at"]) + timedelta(days=options["adjustment_interval_days"]):
        current["status"], current["reasons"] = "cooldown", ["weekly_adjustment_cooldown"]
    elif current["last_adjusted_at"] and any(row["new_sample_count"] < options["min_new_posts_per_category"] for row in categories):
        current["status"], current["reasons"] = "insufficient_new_samples", ["fresh_category_samples_required"]
    else:
        scores = [row["score"] for row in categories]
        separated = max(scores) >= min(scores) * (1 + options["minimum_score_lift"]) and max(scores) - min(scores) >= 0.05
        target = _allocate(categories, current["content_mix"], options) if separated else current["content_mix"]
        if target == current["content_mix"]:
            current["status"] = "ready"
            current["reasons"] = ["bounded_mix_unchanged" if separated else "no_material_score_separation"]
        else:
            current["status"], current["content_mix"] = "adjusted", target
            current["last_adjusted_at"] = stamp(now)
            current["state"].update(last_adjusted_at=stamp(now), last_adjusted_evidence_hash=evidence_hash,
                                    post_ids_at_last_adjustment=sorted(row["post_id"] for group in complete.values() for row in group))
    # Canonical rounding is only for output; gates and allocation use full precision.
    for row in categories:
        for key in ("robust_per_1000", "shrunk_per_1000"):
            row[key] = {metric: round(value, 6) if value is not None else None for metric, value in row[key].items()}
        if row["score"] is not None:
            row["score"] = round(row["score"], 6)
    current["prior_per_1000"] = {key: round(value, 6) if value is not None else None
                                for key, value in current["prior_per_1000"].items()}
    current["id"] = _identity(current)
    if previous and current["id"] == previous["id"]:
        current["previous_id"] = previous.get("previous_id")
    return current
