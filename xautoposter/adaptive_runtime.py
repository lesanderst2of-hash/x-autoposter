"""Connect measured content allocation to the existing publishing worker.

Only registered performance evidence is read. Decisions are appended to the
existing analytics_reports ledger before they may affect candidate selection.
This module does not create tables, alter credentials, call providers or publish.
"""

import copy
from datetime import timedelta
import json
import os
import re

from .analytics import AnalyticsError, Store, analyse, dated, digest, identifier, packed, stamp
from .content_categories import BASELINE_MIX, CATEGORY_VERSION, valid_mix


REPORT_KIND = "adaptive_content_mix"
_TABLE_NAMES = (
    "meta", "posts", "snapshots", "checkpoints", "operations", "account_days",
    "reports", "strategies", "strategy_events", "post_labels",
)
_TABLES = re.compile(r"(?<![.\w])analytics_(?:" + "|".join(_TABLE_NAMES) + r")\b")
_PROVIDERS = ("buffer", "x_official", "csv")
_REQUIRED_METRICS = ("replies", "profile_clicks", "attributed_follows")
# Capabilities of the currently implemented adapters, not claims about every
# subscription/product offered by those services. CSV values still need real
# post-attributed exports; these omissions never become synthetic zeros.
_ADAPTER_MISSING = {"buffer": ["profile_clicks", "attributed_follows"],
                    "x_official": ["attributed_follows"], "csv": []}
_DIAGNOSTIC_STATUSES = {
    "other_provider_only", "no_provider_snapshots", "no_mature_posts",
    "no_matching_window_snapshots", "incomplete_conversion_metrics",
    "insufficient_category_samples", "evidence_available",
}


def _input_status(value, *, collecting):
    provider = value["selected_provider"]
    if not value["snapshot_counts"][provider]:
        return ("other_provider_only" if any(value["snapshot_counts"].values())
                else "no_provider_snapshots")
    if not value["eligible_published_posts"]:
        return "no_mature_posts"
    if not value["measured_posts"]:
        return "no_matching_window_snapshots"
    if value["missing_metrics"]:
        return "incomplete_conversion_metrics"
    return "insufficient_category_samples" if collecting else "evidence_available"


def validate_input_diagnostics(value, decision):
    """Optional old-report-compatible, count-only explanatory metadata.

    This metadata cannot alter allocation identity, sample gates or cooldown.
    Invalid persisted metadata is not displayed as a verified source diagnosis.
    """
    keys = {"version", "observed_at", "selected_provider", "snapshot_counts", "post_counts",
            "eligible_published_posts", "measured_posts", "comparable_posts", "known_metric_posts",
            "missing_metrics", "adapter_missing_metrics", "status"}
    scope = decision.get("requested_scope") or decision.get("scope")

    def count(n):
        return type(n) is int and 0 <= n <= 2**53 - 1

    if (not isinstance(value, dict) or set(value) != keys or type(value["version"]) is not int
            or value["version"] != 1 or type(value["selected_provider"]) is not str
            or value["selected_provider"] not in _PROVIDERS
            or not isinstance(scope, dict) or value["selected_provider"] != scope.get("provider")
            or value["observed_at"] != decision["evaluated_at"]
            or type(value["status"]) is not str or value["status"] not in _DIAGNOSTIC_STATUSES):
        raise AnalyticsError("adaptive_input_diagnostics_invalid")
    for field in ("snapshot_counts", "post_counts", "known_metric_posts"):
        values, expected = value[field], _REQUIRED_METRICS if field == "known_metric_posts" else _PROVIDERS
        if (not isinstance(values, dict) or set(values) != set(expected)
                or any(not count(n) for n in values.values())):
            raise AnalyticsError("adaptive_input_diagnostics_invalid")
    if (any(not count(value[k]) for k in ("eligible_published_posts", "measured_posts", "comparable_posts"))
            or value["comparable_posts"] > value["measured_posts"]
            or value["measured_posts"] > value["eligible_published_posts"]
            or value["measured_posts"] > value["post_counts"][value["selected_provider"]]
            or any(value["post_counts"][p] > value["snapshot_counts"][p] for p in _PROVIDERS)
            or any(n > value["measured_posts"] for n in value["known_metric_posts"].values())
            or value["missing_metrics"] != [k for k in _REQUIRED_METRICS
                                            if value["known_metric_posts"][k] < value["measured_posts"]]
            or value["adapter_missing_metrics"] != _ADAPTER_MISSING[value["selected_provider"]]
            or value["status"] != _input_status(value, collecting=decision["status"] == "collecting")):
        raise AnalyticsError("adaptive_input_diagnostics_invalid")
    return value


def input_diagnostics(store, account, now, report, decision):
    """Distinguish provider selection, observation windows and metric coverage.

    Counts refer to this account's publication period. They do not blend any
    other provider's metrics into the selected strategy or call a provider.
    """
    rows = store.rows(
        "SELECT s.provider,COUNT(*) AS snapshots,COUNT(DISTINCT s.post_id) AS posts "
        "FROM analytics_snapshots s JOIN analytics_posts p ON p.id=s.post_id "
        "WHERE p.account_id=? AND p.published_at>=? AND p.published_at<=? "
        "AND s.source_updated_at>=p.published_at AND s.source_updated_at<=? AND s.observed_at<=? "
        "GROUP BY s.provider",
        (account, stamp(now - timedelta(days=report["period_days"])), stamp(now), stamp(now), stamp(now)),
    )
    snapshots, posts = dict.fromkeys(_PROVIDERS, 0), dict.fromkeys(_PROVIDERS, 0)
    for row in rows:
        if row["provider"] in _PROVIDERS:
            snapshots[row["provider"]], posts[row["provider"]] = row["snapshots"], row["posts"]
    known = {key: report["coverage"][key] for key in _REQUIRED_METRICS}
    value = {"version": 1, "observed_at": stamp(now), "selected_provider": report["provider"],
             "snapshot_counts": snapshots, "post_counts": posts,
             "eligible_published_posts": report["eligible_published_posts"],
             "measured_posts": report["measured_posts"],
             "comparable_posts": sum(row["comparable_count"] for row in decision["categories"]),
             "known_metric_posts": known,
             "missing_metrics": [key for key in _REQUIRED_METRICS if known[key] < report["measured_posts"]],
             "adapter_missing_metrics": list(_ADAPTER_MISSING[report["provider"]])}
    value["status"] = _input_status(value, collecting=decision["status"] == "collecting")
    return validate_input_diagnostics(value, decision)


def runtime_options(cfg):
    """Explicit optional settings; older production files get safe defaults."""
    from .adaptive_strategy import validate_options

    raw = cfg.get("adaptive_content", {})
    if not isinstance(raw, dict) or set(raw) - {
        "enabled", "account_id", "provider", "refresh_hours", "options",
    }:
        raise AnalyticsError("invalid_adaptive_configuration")
    result = {"enabled": True, "account_id": None, "provider": "csv", "refresh_hours": 24,
              "options": {}, **copy.deepcopy(raw)}
    if type(result["enabled"]) is not bool or result["provider"] not in ("buffer", "x_official", "csv"):
        raise AnalyticsError("invalid_adaptive_configuration")
    if type(result["refresh_hours"]) is not int or not 1 <= result["refresh_hours"] <= 168:
        raise AnalyticsError("invalid_adaptive_refresh_interval")
    if result["account_id"] is not None:
        identifier(result["account_id"])
    result["options"] = validate_options(result["options"])
    if result["options"]["checkpoint_hours"] != 72:
        raise AnalyticsError("adaptive_runtime_requires_72_hour_window")
    if result["options"]["snapshot_tolerance_hours"] != 24:
        raise AnalyticsError("adaptive_snapshot_tolerance_not_supported")
    return result


class PublisherAnalyticsStore(Store):
    """Use the existing authenticated session without changing its search_path."""

    def __init__(self, publisher):
        super().__init__(publisher.conn, postgres=publisher.pg)

    def execute(self, sql, params=()):
        if self.postgres:
            sql = _TABLES.sub(lambda match: "xanalytics." + match.group(0), sql)
        return super().execute(sql, params)


def latest_decision(store, account, now):
    from .adaptive_strategy import validate_decision

    before = None
    # Read one record at a time: regular weekly reports share this ledger. A
    # broken/pretty-printed newest record must not expose an older allowance.
    for _ in range(64):
        condition, params = "", (account,)
        if before:
            condition = " AND (created_at<? OR (created_at=? AND id<?))"
            params += (before["created_at"], before["created_at"], before["id"])
        rows = store.rows(
            "SELECT id,created_at,report_json FROM analytics_reports "
            "WHERE account_id=?" + condition + " ORDER BY created_at DESC,id DESC LIMIT 1",
            params,
        )
        if not rows:
            return None
        row = rows[0]
        if dated(row["created_at"]) > dated(now):
            raise AnalyticsError("adaptive_clock_regression")
        try:
            report = json.loads(row["report_json"])
        except (ValueError, TypeError):
            raise AnalyticsError("adaptive_saved_report_unreadable") from None
        if not isinstance(report, dict):
            raise AnalyticsError("adaptive_saved_report_unreadable")
        if report.get("report_kind") == REPORT_KIND or "adaptive_strategy" in report:
            if report.get("report_kind") != REPORT_KIND or report.get("account_id") != account:
                raise AnalyticsError("adaptive_report_identity_mismatch")
            decision = validate_decision(report.get("adaptive_strategy"), now)
            if "input_diagnostics" in decision:
                try:
                    validate_input_diagnostics(decision["input_diagnostics"], decision)
                except AnalyticsError:
                    # Optional explanatory metadata cannot invalidate a verified
                    # saved allocation or expose unvalidated persisted content.
                    decision["input_diagnostics"] = {"status": "invalid"}
            return {"report_id": row["id"], "created_at": row["created_at"], "decision": decision}
        before = row
    raise AnalyticsError("adaptive_saved_report_history_limit")


def refresh_decision(store, account, now, *, provider="csv", options=None,
                     refresh_hours=24, apply=False):
    """One serialized, durable evaluation; preview never spends or changes mix."""
    from .adaptive_strategy import evaluate, validate_decision, validate_options

    account, now = identifier(account), dated(now)
    options = validate_options(options)
    if provider not in ("buffer", "x_official", "csv"):
        raise AnalyticsError("invalid_adaptive_provider")
    if type(refresh_hours) is not int or not 1 <= refresh_hours <= 168:
        raise AnalyticsError("invalid_adaptive_refresh_interval")
    with store.atomic():
        saved = latest_decision(store, account, now)
        previous = saved["decision"] if saved else None
        # Scope checks must run even while an older decision is cached. A source
        # or option change never silently resets the weekly movement allowance.
        if (apply and saved and previous.get("version") == CATEGORY_VERSION
                and previous.get("options") == options
                and (previous.get("scope") or {}).get("account_id") == account
                and (previous.get("scope") or {}).get("provider") == provider
                and dated(saved["created_at"]) + timedelta(hours=refresh_hours) > now):
            return {**copy.deepcopy(previous), "report_id": saved["report_id"], "cached": True}
        report = analyse(store, account, now, provider=provider,
                         age_hours=options["checkpoint_hours"], days=options["period_days"])
        decision = evaluate(report, now, previous=previous, options=options)
        validate_decision(decision, now)
        decision["input_diagnostics"] = input_diagnostics(store, account, now, report, decision)
        if not apply:
            return {**decision, "mode": "preview", "production_changed": False, "api_calls": 0}
        report = {**report, "report_kind": REPORT_KIND, "adaptive_strategy": decision}
        report_hash = digest(packed(report))
        report_id = digest(packed([REPORT_KIND, account, stamp(now), report_hash]))
        week = (now - timedelta(days=now.weekday())).date().isoformat()
        store.execute(
            "INSERT INTO analytics_reports VALUES(?,?,?,?,?,?,'not_requested',NULL,NULL) "
            "ON CONFLICT DO NOTHING",
            (report_id, account, week, stamp(now), packed(report), report_hash),
        )
        # Return only after commit: a rejected/unknown write must never activate
        # an unrecorded adjustment. The caller catches the failure and freezes.
    return {**decision, "report_id": report_id, "cached": False}


def _fallback(publisher, status):
    """On missing analytics, keep the last used allocation in ordinary run history."""
    previous = None
    try:
        rows = publisher.rows(
            "SELECT stats_json FROM runs WHERE stats_json LIKE ? "
            "ORDER BY started_at DESC,id DESC LIMIT 1", ('%"content_strategy":%',),
        )
        if rows:
            previous = json.loads(rows[0]["stats_json"]).get("content_strategy")
    except Exception:
        pass
    if (not isinstance(previous, dict) or type(previous.get("version")) is not int
            or previous["version"] != CATEGORY_VERSION or not valid_mix(previous.get("content_mix"))
            or any(not 10 <= share <= 40 for share in previous["content_mix"].values())
            or not isinstance(previous.get("id"), str)
            or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", previous["id"])):
        previous = {"id": f"baseline:editorial-category-v{CATEGORY_VERSION}", "content_mix": dict(BASELINE_MIX)}
    return {"version": CATEGORY_VERSION, "id": previous["id"],
            "content_mix": dict(previous["content_mix"]), "status": status}


def strategy_loader(cfg, publisher, *, environ=None):
    """Return the production callback; no credentials or providers are created.

It is called under the worker's publishing lock after reconciliation. Inventory
reads published receipts and writes only their analytics registration/checkpoints.
"""
    settings = runtime_options(cfg)
    environ = os.environ if environ is None else environ

    def load(now):
        if not settings["enabled"]:
            return {"version": CATEGORY_VERSION, "id": f"baseline:editorial-category-v{CATEGORY_VERSION}",
                    "content_mix": dict(BASELINE_MIX),
                    "status": "disabled"}
        try:
            store = PublisherAnalyticsStore(publisher)
            if store.rows("SELECT version FROM analytics_meta") != [{"version": 1}]:
                return _fallback(publisher, "analytics_not_installed")
            account = settings["account_id"] or environ.get("ANALYTICS_ACCOUNT_ID")
            if not account:
                accounts = store.rows("SELECT DISTINCT account_id FROM analytics_posts LIMIT 2")
                if len(accounts) != 1:
                    return _fallback(publisher, "account_not_configured")
                account = accounts[0]["account_id"]
            account = identifier(account)
            from .analytics_cli import inventory

            inventory(store, publisher, account, now, apply=True, new_only=True)
            return refresh_decision(
                store, account, now, provider=settings["provider"], options=settings["options"],
                refresh_hours=settings["refresh_hours"], apply=True,
            )
        except AnalyticsError as exc:
            if str(exc) == "adaptive_baseline_outside_option_bounds":
                return _fallback(publisher, "baseline_option_bounds_incompatible")
            return _fallback(publisher, "analytics_unavailable")
        except Exception:
            # No raw SQL/connection strings/provider errors in run summaries.
            return _fallback(publisher, "analytics_unavailable")

    return load
