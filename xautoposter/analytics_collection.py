"""Read-only preparation for collecting real, same-age CSV observations.

The manifest is a work list, not a metric snapshot or a strategy decision. It
never registers posts, binds identities, repairs checkpoints, or contacts APIs.
"""

from datetime import timedelta
import json

from .analytics import (
    AnalyticsError,
    CONTENT_TYPES,
    GROWTH_METRICS,
    POST_METRICS,
    dated,
    identifier,
    metric_values,
    stamp,
    text_value,
)
from .content_categories import CONTENT_TYPES as PURPOSE_CONTENT_TYPES


PROVIDER = "csv"
CHECKPOINT_HOURS = 72
TOLERANCE_HOURS = 24
MAX_LIMIT = 500
REQUIRED_METRICS = ("impressions",) + GROWTH_METRICS
CSV_COLUMNS = (
    "post_id", "account_id", "x_id", "source_updated_at", "observed_at",
) + POST_METRICS


def _snapshot(row):
    if row is None:
        return None
    try:
        metrics = metric_values(json.loads(row["metrics_json"]))
    except (TypeError, ValueError):
        raise AnalyticsError("invalid_collection_snapshot") from None
    missing = [key for key in REQUIRED_METRICS if metrics[key] is None]
    return {
        "id": row["id"],
        "provider": PROVIDER,
        "source_updated_at": stamp(row["source_updated_at"]),
        "observed_at": stamp(row["observed_at"]),
        "metrics": metrics,
        "missing_required_metrics": missing,
        "required_metrics_complete": not missing,
        "positive_impressions": metrics["impressions"] is not None
        and metrics["impressions"] > 0,
    }


def collection_manifest(store, account, now, *, days=28, limit=200):
    """Return a bounded CSV collection plan using existing records only.

    Open windows come first (oldest due first), then upcoming windows, then
    missed windows (most recent first). ``days`` can narrow the publication
    range to 1–90 days, so old missed work never crowds out current collection.
    Snapshot selection exactly follows ``analyse``: the earliest CSV source
    timestamp within publication +72h through +96h, observed by ``now``.
    """
    account = identifier(account)
    now = dated(now)
    if type(days) is not int or not 1 <= days <= 90:
        raise AnalyticsError("invalid_collection_days")
    if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
        raise AnalyticsError("invalid_collection_limit")
    at = stamp(now)
    cutoff = stamp(now - timedelta(days=days))
    opening_publication = stamp(now - timedelta(hours=CHECKPOINT_HOURS))
    closing_publication = stamp(now - timedelta(hours=CHECKPOINT_HOURS + TOLERANCE_HOURS))

    registered = store.rows(
        "SELECT COUNT(*) AS count FROM analytics_posts WHERE account_id=?", (account,),
    )[0]["count"]
    counts = store.rows(
        "SELECT COUNT(*) AS posts_in_period, "
        "COALESCE(SUM(CASE WHEN x_id IS NULL THEN 1 ELSE 0 END),0) AS unresolved_x_ids, "
        "COALESCE(SUM(CASE WHEN published_at>? THEN 1 ELSE 0 END),0) AS waiting, "
        "COALESCE(SUM(CASE WHEN published_at>=? AND published_at<=? "
        "THEN 1 ELSE 0 END),0) AS open, "
        "COALESCE(SUM(CASE WHEN published_at<? THEN 1 ELSE 0 END),0) AS missed "
        "FROM analytics_posts WHERE account_id=? AND published_at>=? AND published_at<=?",
        (opening_publication, closing_publication, opening_publication,
         closing_publication, account, cutoff, at),
    )[0]
    counts = {key: int(value) for key, value in counts.items()}
    counts["registered_posts"] = int(registered)
    posts = store.rows(
        "SELECT id,buffer_id,x_id,published_at,content_type,label_basis,identity_basis "
        "FROM analytics_posts WHERE account_id=? AND published_at>=? AND published_at<=? "
        "ORDER BY CASE WHEN published_at>=? AND published_at<=? THEN 0 "
        "WHEN published_at>? THEN 1 ELSE 2 END, "
        "CASE WHEN published_at>=? THEN published_at END ASC, "
        "CASE WHEN published_at<? THEN published_at END DESC,id ASC LIMIT ?",
        (account, cutoff, at, closing_publication, opening_publication,
         opening_publication, closing_publication, closing_publication, limit),
    )
    labels, snapshots, checkpoints = {}, {}, {}
    windows = {}
    if posts:
        ids = [post["id"] for post in posts]
        marks = ",".join("?" for _ in ids)
        labels = {row["post_id"]: row for row in store.rows(
            "SELECT p.id AS post_id,l.content_type,l.label_basis,l.created_at "
            "FROM analytics_posts p JOIN analytics_post_labels l ON l.id=("
            "SELECT latest.id FROM analytics_post_labels latest WHERE latest.post_id=p.id "
            "AND latest.created_at<=? ORDER BY latest.created_at DESC,latest.id DESC LIMIT 1) "
            f"WHERE p.account_id=? AND p.id IN ({marks})",
            (at, account, *ids),
        )}
        requested = []
        for post in posts:
            published = dated(post["published_at"])
            due = published + timedelta(hours=CHECKPOINT_HOURS)
            deadline = due + timedelta(hours=TOLERANCE_HOURS)
            windows[post["id"]] = (due, deadline)
            requested.extend((post["id"], stamp(due), stamp(min(now, deadline))))
        # The VALUES relation bounds the result to one selected snapshot per
        # returned post without fetching every historical snapshot into memory.
        values = ",".join("(?,?,?)" for _ in ids)
        snapshots = {row["post_id"]: row for row in store.rows(
            f"WITH requested(post_id,due_at,deadline) AS (VALUES {values}) "
            "SELECT s.id,s.post_id,s.source_updated_at,s.observed_at,s.metrics_json "
            "FROM requested r JOIN analytics_snapshots s ON s.id=("
            "SELECT candidate.id FROM analytics_snapshots candidate "
            "WHERE candidate.post_id=r.post_id AND candidate.provider=? "
            "AND candidate.source_updated_at>=r.due_at AND candidate.source_updated_at<=r.deadline "
            "AND candidate.observed_at<=? ORDER BY candidate.source_updated_at,candidate.id LIMIT 1)",
            (*requested, PROVIDER, at),
        )}
        checkpoints = {row["post_id"]: row for row in store.rows(
            "SELECT post_id,status,due_at,deadline,snapshot_id FROM analytics_checkpoints "
            f"WHERE post_id IN ({marks}) AND provider=? AND age_hours=?",
            (*ids, PROVIDER, CHECKPOINT_HOURS),
        )}

    rows = []
    for post in posts:
        post_id = text_value(post["id"], 128)
        xid = identifier(post["x_id"]) if post["x_id"] is not None else None
        label = labels.get(post_id, post)
        if label["content_type"] not in CONTENT_TYPES:
            raise AnalyticsError("invalid_collection_category")
        label_basis = text_value(label["label_basis"], 128)
        category_review_reasons = []
        if label["content_type"] not in PURPOSE_CONTENT_TYPES:
            category_review_reasons.append("purpose_category_required")
        if label_basis.startswith("format_heuristic"):
            category_review_reasons.append("legacy_format_category")
        due, deadline = windows[post_id]
        window_status = "waiting" if now < due else "open" if now <= deadline else "missed"
        existing = _snapshot(snapshots.get(post_id))
        checkpoint = checkpoints.get(post_id)
        if checkpoint is not None:
            checkpoint = {
                "status": checkpoint["status"],
                "due_at": stamp(checkpoint["due_at"]),
                "deadline": stamp(checkpoint["deadline"]),
                "snapshot_id": checkpoint["snapshot_id"],
                "matches_expected_window": dated(checkpoint["due_at"]) == due
                and dated(checkpoint["deadline"]) == deadline,
            }
        csv_row = dict.fromkeys(CSV_COLUMNS, "")
        csv_row.update(post_id=post_id, account_id=account, x_id=xid or "")
        rows.append({
            "post_id": post_id,
            "buffer_id": text_value(post["buffer_id"], 128) if post["buffer_id"] is not None else None,
            "x_id": xid,
            "x_url": "https://x.com/i/web/status/" + xid if xid is not None else None,
            "identity_basis": post["identity_basis"],
            "identity_binding_required": xid is None,
            "content_type": label["content_type"],
            "label_basis": label_basis,
            "label_created_at": stamp(label["created_at"]) if post_id in labels else None,
            "category_review_required": bool(category_review_reasons),
            "category_review_reasons": category_review_reasons,
            "published_at": stamp(post["published_at"]),
            "due_at": stamp(due),
            "deadline": stamp(deadline),
            "window_status": window_status,
            "checkpoint": checkpoint,
            "existing_snapshot": existing,
            "collection_state": "no_snapshot" if existing is None else (
                "complete_fields" if existing["required_metrics_complete"] else "missing_fields"
            ),
            "csv_blank_row": csv_row,
        })
    prerequisites = []
    if not registered:
        prerequisites.append("register_published_posts")
    elif not counts["posts_in_period"]:
        prerequisites.append("no_published_posts_in_period")
    if counts["unresolved_x_ids"]:
        prerequisites.append("bind_actual_x_post_ids")
    return {
        "version": 1,
        "mode": "read_only_collection_manifest",
        "generated_at": at,
        "account_id": account,
        "provider": PROVIDER,
        "days": days,
        "checkpoint_hours": CHECKPOINT_HOURS,
        "snapshot_tolerance_hours": TOLERANCE_HOURS,
        "limit": limit,
        "counts": counts,
        "returned_posts": len(rows),
        "truncated": counts["posts_in_period"] > len(rows),
        "omitted_posts": counts["posts_in_period"] - len(rows),
        "ordering": "open_oldest_due_then_waiting_oldest_due_then_missed_most_recent",
        "prerequisites": prerequisites,
        "required_metrics": list(REQUIRED_METRICS),
        "csv_columns": list(CSV_COLUMNS),
        "posts": rows,
        "notice": (
            "CSV 空白行是待填写模板，不是已测数据。请填写来源实际的指标更新时间和观察时间；"
            "不要用计划时间补填或把当前累计值倒填到过去。已真实保存的 72–96 小时历史快照"
            "可以延后导入，并保留实际时间。字段齐全不代表策略样本门槛已满足。"
        ),
        "api_calls": 0,
        "database_writes": 0,
    }
