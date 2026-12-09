"""Append-only performance evidence. No publishing client and no automatic DDL.

SQLite is for offline development; production uses the same contract in the
separately installed private xanalytics schema. Lifetime snapshots are never
presented as daily account impressions. Missing values always remain unknown.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import csv
import hashlib
import io
import json
from pathlib import Path
import re
import sqlite3
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from .content_categories import CATEGORY_VERSION, CONTENT_TYPES as PURPOSE_CONTENT_TYPES, normalized_category

POST_METRICS = (
    "impressions",
    "likes",
    "replies",
    "reposts",
    "quotes",
    "bookmarks",
    "profile_clicks",
    "attributed_follows",
)
DAY_METRICS = ("impressions", "interactions", "net_follows", "profile_visits", "followers_total")
CONTENT_TYPES = PURPOSE_CONTENT_TYPES + ("quote", "tool_share", "question", "other")
GROWTH_METRICS = ("replies", "profile_clicks", "attributed_follows")
PROVIDERS = ("buffer", "x_official", "csv")
WINDOWS = (24, 72, 168)
LOCK = 739102453
MAX_CSV_BYTES = 1_000_000
MAX_CSV_ROWS = 500


class AnalyticsError(ValueError):
    """Messages are stable codes, never raw provider responses or credentials."""


def utcnow():
    return datetime.now(timezone.utc)


def dated(value):
    if isinstance(value, datetime):
        result = value
    elif isinstance(value, str) and re.fullmatch(
        r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)", value
    ):
        try:
            result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise AnalyticsError("invalid_timestamp") from None
    else:
        raise AnalyticsError("explicit_timestamp_required")
    if result.tzinfo is None:
        raise AnalyticsError("timezone_required")
    return result.astimezone(timezone.utc)


def stamp(value):
    return dated(value).isoformat(timespec="microseconds")


def packed(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _checkpoint_operation_id(row, day):
    return digest(packed([row["post_id"], row["provider"], row["age_hours"], stamp(day)]))


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,24}", value):
        raise AnalyticsError("invalid_x_identifier")
    return value


def text_value(value, maximum=1000):
    if (
        not isinstance(value, str)
        or not value
        or len(value) > maximum
        or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", value)
        or re.search(
            r"(?:Bearer\s+\S+|postgres(?:ql)?://|\b(?:sk-|cfat_)[A-Za-z0-9_-]{12,})", value
        )
    ):
        raise AnalyticsError("invalid_or_sensitive_text")
    return value


def x_id_from_url(raw):
    try:
        u = urlsplit(raw)
        m = re.fullmatch(r"/(?:[A-Za-z0-9_]{1,15}|[1-9][0-9]{15,24}|i/web)/status/([1-9][0-9]{0,24})/?", u.path)
        if (
            u.scheme != "https"
            or u.netloc not in ("x.com", "www.x.com", "twitter.com")
            or u.query
            or u.fragment
            or not m
        ):
            raise ValueError
        return identifier(m[1])
    except (TypeError, ValueError):
        raise AnalyticsError("verified_external_x_link_required") from None


def metric_values(raw, names=POST_METRICS):
    if not isinstance(raw, dict) or set(raw) - set(names):
        raise AnalyticsError("unsupported_metric")
    result = {}
    for key in names:
        value = raw.get(key)
        lower = -1_000_000_000 if key == "net_follows" else 0
        if value is not None and (type(value) is not int or not lower <= value <= 2**53 - 1):
            raise AnalyticsError("invalid_metric_value")
        result[key] = value
    return result


def features(text):
    body = re.sub(r"https://\S+", "", text).strip()
    return {
        "characters": len(body),
        "opening": re.split(r"[。！？!?\n]", body)[0][:160],
        "question_count": body.count("?") + body.count("？"),
        "length_band": "short" if len(body) <= 150 else "medium" if len(body) <= 300 else "long",
    }


def source_metadata(raw):
    """Read original URL lists and the richer, schema-free publication envelope."""
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        value = None
    result = {"source_urls": [], "native_quote": None, "publication_form": "unknown",
              "quote_id": None, "category_legacy": None}
    if isinstance(value, list):
        result["source_urls"] = [url for url in value if isinstance(url, str)]
        return result
    if not isinstance(value, dict):
        return result
    if isinstance(value.get("urls"), list):
        result["source_urls"] = [url for url in value["urls"] if isinstance(url, str)]
    publication = value.get("publication")
    if isinstance(publication, dict):
        form, quote_id = publication.get("format"), publication.get("quote_id")
        if form == "native_quote" and isinstance(quote_id, str) and re.fullmatch(r"[1-9][0-9]{0,24}", quote_id):
            result.update(native_quote=True, publication_form=form, quote_id=quote_id)
        elif form == "standalone" and quote_id is None:
            result.update(native_quote=False, publication_form=form)
    legacy = value.get("category_legacy")
    if (isinstance(legacy, dict) and legacy.get("unknown") is True
            and isinstance(legacy.get("content_type"), str) and 0 < len(legacy["content_type"]) <= 64):
        result["category_legacy"] = legacy
    return result


class Store:
    def __init__(self, conn, *, postgres=False):
        self.conn, self.postgres = conn, postgres
        if not postgres:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=2000")

    @classmethod
    def local(cls, path):
        # Opening an existing store is read-only with respect to schema.
        return cls(sqlite3.connect(path, isolation_level=None))

    def install_local(self):
        if self.postgres:
            raise AnalyticsError("reviewed_migration_required")
        self.conn.executescript(Path(__file__).with_name("analytics_schema.sql").read_text())

    def execute(self, sql, params=()):
        return self.conn.execute(sql.replace("?", "%s") if self.postgres else sql, params)

    def rows(self, sql, params=()):
        return [dict(r) for r in self.execute(sql, params).fetchall()]

    @contextmanager
    def atomic(self):
        if self.postgres:
            with self.conn.transaction():
                self.conn.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK,))
                yield
        else:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield
                self.conn.execute("COMMIT")
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise

    def post(self, local_id):
        rows = self.rows("SELECT * FROM analytics_posts WHERE id=?", (local_id,))
        if len(rows) != 1:
            raise AnalyticsError("known_published_post_required")
        return rows[0]

    def register(
        self,
        *,
        local_id,
        account_id,
        text,
        published_at,
        buffer_id=None,
        x_id=None,
        content_type="other",
        topic="未分类",
        sources=(),
        publication_form=None,
        quote_id=None,
        category_legacy=None,
        copy_version="unknown",
        label_basis="unknown",
        strategy_id=None,
        identity_basis="unresolved",
        now=None,
    ):
        local_id = text_value(local_id, 128)
        account_id = identifier(account_id)
        text = text_value(text, 30000)
        published = dated(published_at)
        now = dated(now or utcnow())
        if published > now or content_type not in CONTENT_TYPES:
            raise AnalyticsError("invalid_publication_metadata")
        if x_id is not None:
            identifier(x_id)
        if identity_basis not in ("unresolved", "buffer_receipt", "owner_csv"):
            raise AnalyticsError("invalid_identity_basis")
        if (x_id is None) != (identity_basis == "unresolved"):
            raise AnalyticsError("identity_evidence_required")
        if buffer_id is not None:
            text_value(buffer_id, 128)
        safe_sources = []
        for url in sources:
            u = urlsplit(url)
            if (
                u.scheme != "https"
                or u.username
                or u.password
                or u.query
                or u.fragment
                or not u.hostname
                or "." not in u.hostname
            ):
                raise AnalyticsError("invalid_source_url")
            safe_sources.append(text_value(url, 2048))
        if len(safe_sources) > 20:
            raise AnalyticsError("too_many_sources")
        if publication_form not in (None, "native_quote", "standalone", "unknown"):
            raise AnalyticsError("invalid_publication_form")
        if publication_form == "native_quote":
            identifier(quote_id)
        elif quote_id is not None:
            raise AnalyticsError("invalid_publication_form")
        if category_legacy is not None and (
                not isinstance(category_legacy, dict) or set(category_legacy) != {"content_type", "unknown"}
                or category_legacy["unknown"] is not True or content_type != "other"):
            raise AnalyticsError("invalid_legacy_category")
        if category_legacy is not None:
            text_value(category_legacy["content_type"], 64)
        source_data = safe_sources
        if publication_form is not None or category_legacy is not None:
            source_data = {"urls": safe_sources, "publication": {
                "format": publication_form or "unknown", "quote_id": quote_id}}
            if category_legacy is not None:
                source_data["category_legacy"] = category_legacy
        values = (
            local_id,
            account_id,
            buffer_id,
            x_id,
            stamp(published),
            text,
            digest(text),
            content_type,
            text_value(topic),
            packed(source_data),
            text_value(copy_version, 128),
            text_value(label_basis, 128),
            strategy_id,
            identity_basis,
            stamp(now),
        )
        with self.atomic():
            old = self.rows("SELECT * FROM analytics_posts WHERE id=?", (local_id,))
            if old:
                # Never silently overwrite content, publication time or attribution.
                columns = (
                    "id",
                    "account_id",
                    "buffer_id",
                    "x_id",
                    "published_at",
                    "text",
                    "text_hash",
                    "content_type",
                    "topic",
                    "sources_json",
                    "copy_version",
                    "label_basis",
                    "strategy_id",
                    "identity_basis",
                )
                if tuple(old[0][k] for k in columns) != values[:-1]:
                    raise AnalyticsError("publication_metadata_conflict")
                return False
            if strategy_id is not None:
                strategy = self.rows(
                    "SELECT * FROM analytics_strategies WHERE id=?", (strategy_id,)
                )
                if (
                    not strategy
                    or strategy[0]["account_id"] != account_id
                    or strategy[0]["status"] != "approved"
                    or dated(strategy[0]["expires_at"]) <= published
                    or dated(strategy[0]["approved_at"]) > published
                ):
                    raise AnalyticsError("approved_trial_required")
            self.execute(
                "INSERT INTO analytics_posts VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", values
            )
        return True

    def label(self, post_id, account_id, content_type, topic, basis, now):
        if content_type not in CONTENT_TYPES:
            raise AnalyticsError("unsupported_content_type")
        topic, basis = text_value(topic, 200), text_value(basis, 128)
        at = stamp(now)
        ident = digest(packed([post_id, at, content_type, topic, basis]))
        with self.atomic():
            post = self.post(post_id)
            if post["account_id"] != account_id:
                raise AnalyticsError("label_account_mismatch")
            self.execute(
                "INSERT INTO analytics_post_labels VALUES(?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                (ident, post_id, at, content_type, topic, basis),
            )
        return ident

    def snapshot(self, post_id, provider, observed_at, source_updated_at, metrics, *, x_id):
        post = self.post(post_id)
        observed, source = dated(observed_at), dated(source_updated_at)
        if (
            provider not in PROVIDERS
            or identifier(x_id) != post["x_id"]
            or source > observed
            or source < dated(post["published_at"])
        ):
            raise AnalyticsError("snapshot_identity_or_time_invalid")
        values = metric_values(metrics)
        payload_hash = digest(packed(values))
        key = digest(packed([post_id, provider, stamp(source)]))
        with self.atomic():
            old = self.rows("SELECT * FROM analytics_snapshots WHERE id=?", (key,))
            if old:
                if old[0]["payload_hash"] != payload_hash:
                    raise AnalyticsError("immutable_snapshot_conflict")
                return key
            self.execute(
                "INSERT INTO analytics_snapshots VALUES(?,?,?,?,?,?,?)",
                (
                    key,
                    post_id,
                    provider,
                    stamp(observed),
                    stamp(source),
                    packed(values),
                    payload_hash,
                ),
            )
            self._match_checkpoints(post_id, provider, source, key)
        return key

    def bind_identity(self, post_id, account_id, x_id, basis):
        identifier(x_id)
        if basis not in ("buffer_receipt", "owner_csv"):
            raise AnalyticsError("identity_evidence_required")
        with self.atomic():
            post = self.post(post_id)
            if post["account_id"] != account_id or post["x_id"] not in (None, x_id):
                raise AnalyticsError("publication_identity_conflict")
            if post["x_id"] is None:
                self.execute(
                    "UPDATE analytics_posts SET x_id=?,identity_basis=? WHERE id=?",
                    (x_id, basis, post_id),
                )

    def _match_checkpoints(self, post_id, provider, source, snapshot_id):
        for row in self.rows(
            "SELECT * FROM analytics_checkpoints WHERE post_id=? AND provider=? AND status IN ('pending','waiting','reserved')",
            (post_id, provider),
        ):
            if dated(row["due_at"]) <= source <= dated(row["deadline"]):
                self.execute(
                    "UPDATE analytics_checkpoints SET status='complete',snapshot_id=? WHERE post_id=? AND provider=? AND age_hours=?",
                    (snapshot_id, post_id, provider, row["age_hours"]),
                )

    def checkpoints(self, post_id, provider):
        if provider not in PROVIDERS:
            raise AnalyticsError("unsupported_provider")
        post = self.post(post_id)
        published = dated(post["published_at"])
        with self.atomic():
            for age in WINDOWS:
                due = published + timedelta(hours=age)
                self.execute(
                    "INSERT INTO analytics_checkpoints VALUES(?,?,?,?,?,'pending',NULL,NULL) ON CONFLICT DO NOTHING",
                    (post_id, provider, age, stamp(due), stamp(due + timedelta(hours=24))),
                )
            for s in self.rows(
                "SELECT id,source_updated_at FROM analytics_snapshots WHERE post_id=? AND provider=? ORDER BY source_updated_at",
                (post_id, provider),
            ):
                self._match_checkpoints(post_id, provider, dated(s["source_updated_at"]), s["id"])

    def plan(self, account_id, provider, now):
        identifier(account_id)
        if provider not in PROVIDERS:
            raise AnalyticsError("unsupported_provider")
        now = dated(now)
        # A reserved operation survives crashes; no automatic retry can double-bill.
        stops = self.rows(
            "SELECT id,status,error_code FROM analytics_operations WHERE account_id=? AND provider=? AND (status IN ('reserved','unknown','auth_failed','rate_limited','permission_denied','invalid_response')) ORDER BY created_at DESC",
            (account_id, provider),
        )
        rows = self.rows(
            "SELECT c.*,p.account_id,p.x_id FROM analytics_checkpoints c JOIN analytics_posts p ON p.id=c.post_id WHERE p.account_id=? AND c.provider=? AND c.status IN ('pending','waiting') ORDER BY c.due_at,c.post_id",
            (account_id, provider),
        )
        day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        attempted = {r["id"] for r in self.rows(
            "SELECT id FROM analytics_operations WHERE account_id=? AND provider=? "
            "AND created_at>=? AND created_at<?",
            (account_id, provider, stamp(day), stamp(day + timedelta(days=1))),
        )}
        return {
            "stopped": stops,
            "due": [
                r
                for r in rows
                if dated(r["due_at"]) <= now <= dated(r["deadline"])
                and (r["x_id"] or provider == "buffer")
                # Filter before the caller limits its batch. A waiting window
                # already sampled today must not hide another eligible post.
                and _checkpoint_operation_id(r, day) not in attempted
            ],
            "missed": [r for r in rows if now > dated(r["deadline"])],
            "unresolved_x_ids": sum(r["x_id"] is None for r in rows),
        }

    def reserve_checkpoint(self, row, now, *, max_calls, max_reserved_usd, call_reserve_usd):
        if max_calls <= 0 or max_reserved_usd < call_reserve_usd or call_reserve_usd < 0:
            raise AnalyticsError("analytics_budget_disabled")
        now = dated(now)
        day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        op = _checkpoint_operation_id(row, day)
        with self.atomic():
            plan = self.plan(row["account_id"], row["provider"], now)
            if plan["stopped"]:
                raise AnalyticsError("provider_stopped_reconciliation_required")
            # Keep the atomic recheck even though plan excludes today's work.
            # Another worker may have completed the same window since planning.
            if self.rows("SELECT id FROM analytics_operations WHERE id=?", (op,)):
                raise AnalyticsError("already_attempted_this_utc_day")
            if not any(
                r["post_id"] == row["post_id"] and r["age_hours"] == row["age_hours"]
                for r in plan["due"]
            ):
                raise AnalyticsError("checkpoint_not_due")
            usage = self.rows(
                "SELECT COUNT(*) AS calls,COALESCE(SUM(reserved_usd),0) AS cost FROM analytics_operations WHERE account_id=? AND provider=? AND created_at>=?",
                (row["account_id"], row["provider"], stamp(day)),
            )[0]
            if (
                usage["calls"] >= max_calls
                or usage["cost"] + call_reserve_usd > max_reserved_usd + 1e-12
            ):
                raise AnalyticsError("analytics_daily_limit")
            self.execute(
                "INSERT INTO analytics_operations VALUES(?,?,?,?,?,NULL,?,?,NULL,NULL,NULL)",
                (
                    op,
                    row["account_id"],
                    row["provider"],
                    "post_metrics",
                    stamp(now),
                    "reserved",
                    call_reserve_usd,
                ),
            )
            self.execute(
                "UPDATE analytics_checkpoints SET status='reserved',operation_id=? WHERE post_id=? AND provider=? AND age_hours=?",
                (op, row["post_id"], row["provider"], row["age_hours"]),
            )
        return op

    def finish(self, operation, status, now, *, error=None):
        allowed = (
            "success",
            "unknown",
            "auth_failed",
            "rate_limited",
            "permission_denied",
            "budget_blocked",
            "invalid_response",
        )
        if status not in allowed:
            raise AnalyticsError("invalid_operation_status")
        with self.atomic():
            op = self.rows("SELECT * FROM analytics_operations WHERE id=?", (operation,))
            if not op or op[0]["status"] != "reserved":
                raise AnalyticsError("operation_not_reserved")
            self.execute(
                "UPDATE analytics_operations SET status=?,finished_at=?,error_code=? WHERE id=?",
                (status, stamp(now), error, operation),
            )
            checkpoint_state = "waiting" if status in ("success", "budget_blocked") else "stopped"
            self.execute(
                "UPDATE analytics_checkpoints SET status=? WHERE operation_id=? AND status='reserved'",
                (checkpoint_state, operation),
            )

    def resolve_stop(self, operation, evidence, now):
        # Resolution documents the outcome; this failed checkpoint is not reopened.
        evidence = text_value(evidence, 1000)
        with self.atomic():
            rows = self.rows("SELECT status FROM analytics_operations WHERE id=?", (operation,))
            if not rows or rows[0]["status"] not in (
                "reserved",
                "unknown",
                "auth_failed",
                "rate_limited",
                "permission_denied",
                "invalid_response",
            ):
                raise AnalyticsError("unresolved_operation_required")
            self.execute(
                "UPDATE analytics_operations SET status='resolved',evidence=?,finished_at=? WHERE id=?",
                (evidence, stamp(now), operation),
            )
            self.execute(
                "UPDATE analytics_checkpoints SET status='stopped' WHERE operation_id=? AND status='reserved'",
                (operation,),
            )


def parse_csv(raw, kind, now):
    if not isinstance(raw, bytes) or len(raw) > MAX_CSV_BYTES:
        raise AnalyticsError("csv_size_limit")
    names = POST_METRICS if kind == "posts" else DAY_METRICS if kind == "account" else None
    if names is None:
        raise AnalyticsError("csv_kind_required")
    required = (
        ("post_id", "account_id", "x_id", "source_updated_at", "observed_at")
        if kind == "posts"
        else ("account_id", "day", "observed_at")
    )
    try:
        reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")), strict=True)
        fields = reader.fieldnames or []
        if (
            len(fields) != len(set(fields))
            or not set(required) <= set(fields)
            or set(fields) - set(required + names)
        ):
            raise AnalyticsError("csv_columns_invalid")
        rows = []
        for row in reader:
            if len(rows) >= MAX_CSV_ROWS or None in row or any(v is None for v in row.values()):
                raise AnalyticsError("csv_row_limit_or_shape")
            parsed = {key: row[key].strip() for key in required}
            identifier(parsed["account_id"])
            if dated(parsed["observed_at"]) > dated(now):
                raise AnalyticsError("future_observation")
            values = {}
            for key in names:
                value = row.get(key, "").strip()
                if value in ("", "unknown", "未知"):
                    values[key] = None
                elif re.fullmatch(r"-?[0-9]{1,16}", value):
                    values[key] = int(value)
                else:
                    raise AnalyticsError("csv_metric_not_integer")
            parsed["metrics"] = metric_values(values, names)
            if kind == "posts":
                identifier(parsed["x_id"])
                text_value(parsed["post_id"], 128)
                if dated(parsed["source_updated_at"]) > dated(parsed["observed_at"]):
                    raise AnalyticsError("future_source_timestamp")
            else:
                day = datetime.strptime(parsed["day"], "%Y-%m-%d").date()
                if day.isoformat() != parsed["day"] or day >= dated(parsed["observed_at"]).date():
                    raise AnalyticsError("completed_utc_day_required")
            rows.append(parsed)
        if not rows:
            raise AnalyticsError("csv_empty")
        return rows
    except (UnicodeError, csv.Error, OverflowError, ValueError) as error:
        if isinstance(error, AnalyticsError):
            raise
        raise AnalyticsError("csv_invalid") from None


def import_csv(store, raw, kind, account_id, now, *, apply=False):
    rows = parse_csv(raw, kind, now)
    identifier(account_id)
    staged = {}
    for row in rows:
        if row["account_id"] != account_id:
            raise AnalyticsError("csv_wrong_account")
        if kind == "posts":
            post = store.post(row["post_id"])
            if post["account_id"] != account_id or post["x_id"] != row["x_id"]:
                raise AnalyticsError("csv_post_identity_not_registered")
            if dated(row["source_updated_at"]) < dated(post["published_at"]):
                raise AnalyticsError("snapshot_before_publication")
            key = (row["post_id"], stamp(row["source_updated_at"]))
        else:
            key = (account_id, row["day"])
        value = digest(packed(row["metrics"]))
        if key in staged and staged[key][0] != value:
            raise AnalyticsError("csv_duplicate_conflict")
        staged[key] = (value, row)
    # Validate the whole file against existing immutable evidence before writing.
    with store.atomic():
        for key, (value, row) in staged.items():
            old = (
                store.rows(
                    "SELECT payload_hash FROM analytics_snapshots WHERE post_id=? AND provider='csv' AND source_updated_at=?",
                    key,
                )
                if kind == "posts"
                else store.rows(
                    "SELECT payload_hash FROM analytics_account_days WHERE account_id=? AND provider='csv' AND day=?",
                    key,
                )
            )
            if old and old[0]["payload_hash"] != value:
                raise AnalyticsError("immutable_csv_conflict")
        if apply:
            for key, (value, row) in staged.items():
                if kind == "posts":
                    sid = digest(packed([row["post_id"], "csv", key[1]]))
                    store.execute(
                        "INSERT INTO analytics_snapshots VALUES(?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                        (
                            sid,
                            row["post_id"],
                            "csv",
                            stamp(row["observed_at"]),
                            key[1],
                            packed(row["metrics"]),
                            value,
                        ),
                    )
                    store._match_checkpoints(
                        row["post_id"], "csv", dated(row["source_updated_at"]), sid
                    )
                else:
                    store.execute(
                        "INSERT INTO analytics_account_days VALUES(?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                        (
                            account_id,
                            "csv",
                            row["day"],
                            stamp(row["observed_at"]),
                            packed(row["metrics"]),
                            value,
                        ),
                    )
    return {
        "mode": "imported" if apply else "preview",
        "unique_rows": len(staged),
        "input_rows": len(rows),
        "api_calls": 0,
        "provider": "csv",
        "provenance": "owner_supplied_export_not_api_verified",
    }


def per_thousand(metrics):
    views = metrics["impressions"]
    return {
        key: (
            round(value * 1000 / views, 4)
            if value is not None and views is not None and views > 0
            else None
        )
        for key, value in metrics.items()
        if key != "impressions"
    }


def growth_comparable(row):
    """A measured conversion cohort, distinct from the optimizer's stricter gates."""
    return all(row["per_1000"][key] is not None for key in GROWTH_METRICS)


def analyse(store, account_id, now, *, provider="buffer", age_hours=24, days=28):
    identifier(account_id)
    now = dated(now)
    if provider not in PROVIDERS or age_hours not in WINDOWS or not 7 <= days <= 90:
        raise AnalyticsError("invalid_analysis_window")
    posts = store.rows(
        "SELECT * FROM analytics_posts WHERE account_id=? AND published_at>=? AND published_at<=? ORDER BY published_at,id",
        (account_id, stamp(now - timedelta(days=days)), stamp(now)),
    )
    rows = []
    for post in posts:
        labels = store.rows(
            "SELECT content_type,topic,label_basis FROM analytics_post_labels WHERE post_id=? AND created_at<=? ORDER BY created_at DESC,id DESC LIMIT 1",
            (post["id"], stamp(now)),
        )
        if labels:
            post = {**post, **labels[0]}
        sources = source_metadata(post["sources_json"])
        category = normalized_category(post["content_type"], post["label_basis"])
        legacy = sources.pop("category_legacy")
        if not labels and legacy is not None and post["content_type"] == "other":
            category.update(legacy_content_type=legacy["content_type"], legacy_category_unknown=True)
        published = dated(post["published_at"])
        due = published + timedelta(hours=age_hours)
        if due > now:
            continue
        snapshots = store.rows(
            "SELECT * FROM analytics_snapshots WHERE post_id=? AND provider=? AND source_updated_at>=? AND source_updated_at<=? AND observed_at<=? ORDER BY source_updated_at,id LIMIT 1",
            (
                post["id"],
                provider,
                stamp(due),
                stamp(min(now, due + timedelta(hours=24))),
                stamp(now),
            ),
        )
        if not snapshots:
            continue
        snap = snapshots[0]
        metrics = metric_values(json.loads(snap["metrics_json"]))
        rates = per_thousand(metrics)
        total = (
            sum(metrics[k] for k in ("likes", "replies", "reposts", "quotes"))
            if all(metrics[k] is not None for k in ("likes", "replies", "reposts", "quotes"))
            else None
        )
        rows.append(
            {
                "post_id": post["id"],
                "x_id": post["x_id"],
                "published_at": post["published_at"],
                "text": post["text"],
                **category,
                "topic": post["topic"],
                "copy_version": post["copy_version"],
                "strategy_id": post["strategy_id"],
                "label_basis": post["label_basis"],
                **sources,
                "provider": provider,
                "snapshot_id": snap["id"],
                "source_updated_at": snap["source_updated_at"],
                "observed_at": snap["observed_at"],
                "actual_age_hours": round(
                    (dated(snap["source_updated_at"]) - published).total_seconds() / 3600, 3
                ),
                "metrics": metrics,
                "per_1000": rates,
                "interactions": total,
                "interactions_per_1000": round(total * 1000 / metrics["impressions"], 4)
                if total is not None and metrics["impressions"]
                else None,
                "features": features(post["text"]),
                "length_band": features(post["text"])["length_band"],
                "question_form": "question"
                if features(post["text"])["question_count"]
                else "no_question",
                "hour_china": published.astimezone(ZoneInfo("Asia/Shanghai")).hour,
            }
        )

    def group(key):
        result = []

        def label_for(r):
            return "baseline" if r[key] is None else str(r[key])

        for label in sorted({label_for(r) for r in rows}):
            subset = [r for r in rows if label_for(r) == label]
            comparable = [r for r in subset if r["per_1000"]["likes"] is not None]
            rates = {}
            counts = {}
            totals = {}
            denominators = {}
            metric_coverage = {}
            for metric in POST_METRICS[1:]:
                known = [
                    r
                    for r in subset
                    if r["metrics"]["impressions"] and r["metrics"][metric] is not None
                ]
                denominator = sum(r["metrics"]["impressions"] for r in known)
                rates[metric] = (
                    round(sum(r["metrics"][metric] for r in known) * 1000 / denominator, 4)
                    if denominator
                    else None
                )
                counts[metric] = len(known)
                totals[metric] = sum(r["metrics"][metric] for r in known) if known else None
                denominators[metric] = denominator if known else None
                metric_coverage[metric] = {
                    "known_posts": len(known),
                    "eligible_posts": len(subset),
                    "fraction": round(len(known) / len(subset), 4),
                }
            impressions = [r["metrics"]["impressions"] for r in subset
                           if r["metrics"]["impressions"] is not None]
            growth_count = sum(growth_comparable(r) for r in subset)
            result.append(
                {
                    "label": label,
                    "sample_count": len(subset),
                    "comparable_count": len(comparable),
                    "growth_comparable_count": growth_count,
                    "total_impressions": sum(impressions) if impressions else None,
                    "impression_sample_count": len(impressions),
                    "per_1000": rates,
                    "metric_sample_counts": counts,
                    "metric_totals": totals,
                    "metric_impressions": denominators,
                    "metric_coverage": metric_coverage,
                    "confidence": "descriptive_only" if len(comparable) >= 10 else "insufficient",
                    "growth_conclusion": "descriptive_only" if growth_count >= 20 else "insufficient",
                    "post_ids": [r["post_id"] for r in subset],
                }
            )
        return result

    rankings = sorted(
        rows,
        key=lambda r: (
            -int(r["per_1000"]["replies"] is not None),
            -(r["per_1000"]["replies"] or 0),
            -dated(r["published_at"]).timestamp(),
            r["post_id"],
        ),
    )
    account_days = [
        {
            "day": r["day"],
            "provider": r["provider"],
            "observed_at": r["observed_at"],
            "metrics": metric_values(json.loads(r["metrics_json"]), DAY_METRICS),
        }
        for r in store.rows(
            "SELECT * FROM analytics_account_days WHERE account_id=? AND provider=? AND day>=? AND observed_at<=? ORDER BY day",
            (account_id, "csv", (now - timedelta(days=days)).date().isoformat(), stamp(now)),
        )
    ]
    coverage = {k: sum(r["metrics"][k] is not None for r in rows) for k in POST_METRICS}
    operations = store.rows(
        "SELECT provider,status,COUNT(*) AS requests,COUNT(actual_usd) AS settled_requests,SUM(reserved_usd) AS reserved_usd,SUM(actual_usd) AS actual_usd,MAX(created_at) AS last_requested_at,MAX(finished_at) AS last_finished_at FROM analytics_operations WHERE account_id=? AND created_at>=? GROUP BY provider,status",
        (account_id, stamp(now - timedelta(days=days))),
    )
    comparable = sum(r["per_1000"]["likes"] is not None for r in rows)
    growth_count = sum(growth_comparable(r) for r in rows)
    return {
        "version": 1,
        "category_version": CATEGORY_VERSION,
        "account_id": account_id,
        "observed_at": stamp(now),
        "provider": provider,
        "checkpoint_hours": age_hours,
        "snapshot_tolerance_hours": 24,
        "period_days": days,
        "eligible_published_posts": sum(
            dated(p["published_at"]) + timedelta(hours=age_hours) <= now for p in posts
        ),
        "measured_posts": len(rows),
        "comparable_posts": comparable,
        "growth_comparable_posts": growth_count,
        "conversion_metrics": list(GROWTH_METRICS),
        "growth_conclusion": "insufficient" if growth_count < 20 else "descriptive_only",
        "coverage": coverage,
        "conclusion": "insufficient" if comparable < 10 else "descriptive_only",
        "rankings": rankings,
        "ranking_metric": "replies",
        "content_types": group("content_type"),
        "publication_forms": group("publication_form"),
        "posting_hours_china": group("hour_china"),
        "copy_versions": group("copy_version"),
        "strategies": group("strategy_id"),
        "topics": group("topic"),
        "length_bands": group("length_band"),
        "question_forms": group("question_form"),
        "opening_examples": [
            {
                "post_id": r["post_id"],
                "opening": r["features"]["opening"],
                "likes_per_1000": r["per_1000"]["likes"],
                "replies_per_1000": r["per_1000"]["replies"],
                "profile_clicks_per_1000": r["per_1000"]["profile_clicks"],
                "attributed_follows_per_1000": r["per_1000"]["attributed_follows"],
            }
            for r in sorted(rows, key=lambda r: (-dated(r["published_at"]).timestamp(),
                                                r["post_id"]))[:10]
        ],
        "opening_examples_basis": "latest_published_examples_not_success_templates",
        "account_daily": account_days,
        "operations": operations,
        "notices": [
            "同一来源、同一观察窗口比较；实际采样年龄逐条显示。",
            "每千次曝光互动不是内容质量或因果证明，争论也会增加回复。",
            "每日账号指标仅来自人工导入的完整 UTC 日数据；累计帖子计数不冒充当天增量。",
            "单帖主页点击与明确归因的新增关注按每千次曝光计算；账号每日主页访问和净增关注不分摊给帖子。",
            "目前单帖新增关注仅支持明确归因的本人 CSV；缺失数据为未知，不补零。",
            "本报告仅描述观察关系；动态配比读取服务器已保存的固定 72 小时评估，筛选页面不会重新调整。",
        ],
    }
