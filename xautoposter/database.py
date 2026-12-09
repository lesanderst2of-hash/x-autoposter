"""Persistent history, session lock, atomic state transitions and spend ledger."""

import json
import os
import sqlite3
import uuid
from urllib.parse import urlsplit
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

from .util import iso
from .security import local_file_lock
from .publication import publication_for


class Database:
    def __init__(self, url, initialize=False):
        self.pg = url.startswith(("postgres://", "postgresql://"))
        self.url = url
        self.lock_handle = None
        if self.pg:
            import psycopg
            from psycopg.rows import dict_row

            # Session pooler required: transaction pooling breaks session advisory locks.
            self.conn = psycopg.connect(
                url, autocommit=True, row_factory=dict_row, connect_timeout=15
            )
            self.conn.execute("SET statement_timeout='20s'")
            if initialize:
                self.conn.execute("CREATE SCHEMA IF NOT EXISTS xautoposter")
            self.conn.execute("SET search_path TO xautoposter")
        else:
            path = url.removeprefix("sqlite:///")
            if path != ":memory:":
                Path(path).parent.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(path, timeout=15, isolation_level=None)
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA foreign_keys=ON")
            self.conn.execute("PRAGMA busy_timeout=15000")
        if initialize:
            self.initialize()

    def execute(self, sql, params=()):
        return self.conn.execute(sql.replace("?", "%s") if self.pg else sql, params)

    def rows(self, sql, params=()):
        return [dict(r) for r in self.execute(sql, params).fetchall()]

    def one(self, sql, params=()):
        row = self.execute(sql, params).fetchone()
        return dict(row) if row else None

    def initialize(self):
        core = Path(__file__).resolve().parent / "schema.sql"
        sql = core.read_text(encoding="utf-8")
        if self.pg:
            with self.transaction():
                # This trusted, parameter-free script uses PostgreSQL's SQL parser.
                # Splitting at ';' corrupts comments, quoted strings and function bodies.
                self.conn.execute(
                    sql.replace("CREATE VIEW IF NOT EXISTS", "CREATE OR REPLACE VIEW"),
                    prepare=False,
                )
        else:
            try:
                self.conn.executescript("BEGIN IMMEDIATE;\n" + sql + "\nCOMMIT;")
            except BaseException:
                if self.conn.in_transaction:
                    self.conn.rollback()
                raise
        version = self.one("SELECT MAX(version) AS v FROM schema_version")["v"]
        if version != 2:
            raise ValueError("Unsupported database schema version")

    @contextmanager
    def transaction(self):
        self.execute("BEGIN" if self.pg else "BEGIN IMMEDIATE")
        try:
            yield
            self.execute("COMMIT")
        except BaseException:
            self.execute("ROLLBACK")
            raise

    @contextmanager
    def lock(self):
        if self.pg:
            acquired = self.one("SELECT pg_try_advisory_lock(739102445) AS acquired")["acquired"]
        else:
            # Separate fd avoids an open SQLite transaction across external HTTP calls.
            self.lock_handle = open(self.url.removeprefix("sqlite:///") + ".lock", "a+b")
            try:
                if os.name == "nt":
                    import msvcrt

                    if os.fstat(self.lock_handle.fileno()).st_size == 0:
                        self.lock_handle.write(b"\0")
                        self.lock_handle.flush()
                    self.lock_handle.seek(0)
                    msvcrt.locking(self.lock_handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(self.lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except OSError:
                acquired = False
        try:
            yield bool(acquired)
        finally:
            if self.pg and acquired:
                self.execute("SELECT pg_advisory_unlock(739102445)")
            if self.lock_handle:
                self.lock_handle.close()
                self.lock_handle = None

    @contextmanager
    def tracking_lock(self):
        """Independent read-collection lease; never uses the publishing lock."""
        if not self.pg:
            with local_file_lock(self.url.removeprefix("sqlite:///") + ".x-tracker.lock") as acquired:
                yield acquired
            return
        acquired = bool(self.one("SELECT pg_try_advisory_lock(739102447) AS acquired")["acquired"])
        try:
            yield acquired
        finally:
            if acquired:
                self.execute("SELECT pg_advisory_unlock(739102447)")

    def close(self):
        self.conn.close()

    def paused(self):
        return self.one("SELECT * FROM control WHERE id=1")

    def set_paused(self, value, reason, now):
        self.execute(
            "UPDATE control SET paused=?,reason=?,updated_at=? WHERE id=1",
            (int(value), reason, iso(now)),
        )

    def event(self, kind, message, now, severity="warning"):
        self.execute(
            "INSERT INTO events VALUES(?,?,?,?,?)",
            (str(uuid.uuid4()), iso(now), severity, kind, message[:1000]),
        )

    def start_run(self, run_id, bucket, now):
        return (
            self.execute(
                "INSERT INTO runs(id,bucket,status,started_at) VALUES(?,?,?,?) ON CONFLICT DO NOTHING",
                (run_id, bucket, "running", iso(now)),
            ).rowcount
            == 1
        )

    def finish_run(self, run_id, status, now, stats, error=None):
        self.execute(
            "UPDATE runs SET status=?,finished_at=?,stats_json=?,error=? WHERE id=?",
            (status, iso(now), json.dumps(stats, ensure_ascii=False), error, run_id),
        )

    def add_news(self, items, now):
        for item in items:
            # Attachments travel with the current collection and durable content
            # checkpoints, not the legacy news columns. No schema upgrade is needed.
            item = {key: value for key, value in item.items() if key != "media"}
            columns = list(item) + ["fetched_at"]
            self.execute(
                "INSERT INTO news("
                + ",".join(columns)
                + ") VALUES("
                + ",".join("?" for _ in columns)
                + ") ON CONFLICT DO NOTHING",
                tuple(item.values()) + (iso(now),),
            )

    def refresh_sources(self, sources):
        for src in sources:
            if src.get("kind") == "x_snapshot":
                # Snapshot identity belongs to the actual original author.
                continue
            self.execute(
                "UPDATE news SET trust=?,primary_source=?,publisher=? WHERE source_id=?",
                (
                    src["trust"],
                    int(src.get("primary", False)),
                    src.get("publisher", urlsplit(src["url"]).hostname),
                    src["id"],
                ),
            )

    def fresh_news(self, cutoff, limit, source_ids=None, news_ids=None):
        if source_ids == [] or news_ids == []:
            return []
        clause = (
            " AND source_id IN (" + ",".join("?" for _ in source_ids) + ")"
            if source_ids is not None
            else ""
        )
        id_clause = (
            " AND id IN (" + ",".join("?" for _ in news_ids) + ")"
            if news_ids is not None else ""
        )
        return self.rows(
            "SELECT * FROM news WHERE used=0 AND evaluated_at IS NULL AND published_at>=?"
            + clause
            + id_clause
            + " AND NOT EXISTS (SELECT 1 FROM news AS used_news WHERE used_news.title_hash=news.title_hash AND used_news.used=1) ORDER BY trust DESC,published_at DESC LIMIT ?",
            (iso(cutoff), *(source_ids or []), *(news_ids or []), limit),
        )

    def mark_evaluated(self, ids, now):
        for item_id in ids:
            self.execute("UPDATE news SET evaluated_at=? WHERE id=?", (iso(now), item_id))

    def content_job(self, config_hash, now):
        self.execute(
            "UPDATE content_jobs SET status='discarded',updated_at=? WHERE status IN ('collected','selected','drafted') AND (expires_at<=? OR config_hash<>?)",
            (iso(now), iso(now), config_hash),
        )
        row = self.one(
            "SELECT * FROM content_jobs WHERE status IN ('collected','selected','drafted') ORDER BY created_at LIMIT 1"
        )
        if row:
            row["payload"] = json.loads(row["payload_json"])
        return row

    def save_content_job(self, job_id, config_hash, status, payload, expires_at, now):
        self.execute(
            "INSERT INTO content_jobs(id,config_hash,status,payload_json,expires_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET status=excluded.status,payload_json=excluded.payload_json,expires_at=excluded.expires_at,updated_at=excluded.updated_at",
            (
                job_id,
                config_hash,
                status,
                json.dumps(payload, ensure_ascii=False),
                iso(expires_at),
                iso(now),
                iso(now),
            ),
        )

    def retire_content_job(self, job_id, status, now):
        if status not in ("complete", "discarded"):
            raise ValueError("Invalid terminal content job state")
        self.execute(
            "UPDATE content_jobs SET status=?,updated_at=? WHERE id=?",
            (status, iso(now), job_id),
        )

    def guarded_reserve(self, provider, stage, model, cost, now, limits):
        """Atomic check + reservation across all workers and paid previews."""
        from .ai import BudgetExceeded

        with self.transaction():
            if self.pg:
                self.execute("SELECT pg_advisory_xact_lock(739102446)")
            for cutoff, maximum, measure in limits:
                total = self.api_total(provider, cutoff)
                extra = cost if measure == "cost" else 1
                if total[measure] + extra > maximum:
                    raise BudgetExceeded("budget", {"provider": provider, "measure": measure,
                        "since_utc": iso(cutoff), "limit": maximum, "current_total": total[measure],
                        "required_extra": cost if measure == "cost" else 1})
            return self.reserve_api(provider, stage, model, cost, now)

    def content_failure(self, now, maximum=2):
        row = self.one(
            "SELECT * FROM content_jobs WHERE status IN ('collected','selected','drafted') ORDER BY created_at LIMIT 1"
        )
        if not row:
            return
        with self.transaction():
            self.execute(
                "UPDATE content_jobs SET failures=failures+1,updated_at=? WHERE id=?",
                (iso(now), row["id"]),
            )
            if row["failures"] + 1 >= maximum:
                payload = json.loads(row["payload_json"])
                ids = [n["id"] for n in payload.get("news", [])] or [
                    n for c in payload.get("clusters", []) for n in c["news_ids"]
                ]
                self.mark_evaluated(ids, now)
                self.retire_content_job(row["id"], "discarded", now)

    def recent_posts(self, cutoff):
        return self.rows(
            "SELECT * FROM posts WHERE generated_at>=? AND status NOT IN ('rejected','expired') ORDER BY generated_at DESC",
            (iso(cutoff),),
        )

    def add_post(self, p, now):
        with self.transaction():
            self.execute(
                "INSERT INTO topics(id,label,created_at) VALUES(?,?,?) ON CONFLICT DO NOTHING",
                (p["topic_id"], p["topic_label"], iso(now)),
            )
            fields = (
                "id",
                "topic_id",
                "text",
                "text_hash",
                "evidence_json",
                "quality_score",
                "value_score",
                "generated_at",
                "expires_at",
                "status",
                "run_id",
                "updated_at",
            )
            result = self.execute(
                "INSERT INTO posts("
                + ",".join(fields)
                + ") VALUES("
                + ",".join("?" for _ in fields)
                + ") ON CONFLICT DO NOTHING",
                tuple(p.get(k) for k in fields),
            )
            if result.rowcount != 1:
                return False
            for item_id in p["news_ids"]:
                self.execute("UPDATE news SET used=1 WHERE id=?", (item_id,))
        return True

    def posts(self, statuses):
        marks = ",".join("?" for _ in statuses)
        return self.rows(
            f"SELECT posts.*, topics.label AS topic_label FROM posts JOIN topics ON topics.id=posts.topic_id WHERE posts.status IN ({marks}) ORDER BY posts.generated_at",
            tuple(statuses),
        )

    def update_post(self, post_id, now, **fields):
        allowed = {
            "status",
            "due_at",
            "buffer_id",
            "submitted_at",
            "published_at",
            "error",
        }
        if not set(fields) <= allowed:
            raise ValueError("Invalid post update")
        fields["updated_at"] = iso(now)
        self.execute(
            "UPDATE posts SET " + ",".join(k + "=?" for k in fields) + " WHERE id=?",
            tuple(fields.values()) + (post_id,),
        )

    def claim(self, post_id, due, now, *, publication=None):
        if publication is not None:
            # Pin the wire text and quoted source in the same transaction that
            # claims delivery. A crash must never leave an unknown representation.
            with self.transaction():
                row = self.one(
                    "SELECT text,evidence_json FROM posts WHERE id=? AND status='ready'",
                    (post_id,),
                )
                if not row:
                    return False
                evidence = json.loads(row["evidence_json"])
                evidence["publication"] = publication
                encoded = json.dumps(evidence, ensure_ascii=False)
                # Validate against the current stored approval before any write.
                publication_for({"text": row["text"], "evidence_json": encoded})
                return self.execute(
                    "UPDATE posts SET status='sending',due_at=?,submitted_at=?,updated_at=?,"
                    "evidence_json=? WHERE id=? AND status='ready'",
                    (iso(due), iso(now), iso(now), encoded, post_id),
                ).rowcount == 1
        return (
            self.execute(
                "UPDATE posts SET status='sending',due_at=?,submitted_at=?,updated_at=? WHERE id=? AND status='ready'",
                (iso(due), iso(now), iso(now), post_id),
            ).rowcount
            == 1
        )

    def unbound_published_posts(self, limit=50):
        return self.rows(
            "SELECT * FROM posts WHERE status='published' AND buffer_id IS NOT NULL "
            "AND evidence_json NOT LIKE ? ORDER BY published_at DESC,id DESC LIMIT ?",
            ('%"delivery_receipt"%', limit),
        )

    def record_published_receipt(self, post_id, remote, now, *, channel_id, account_id):
        from .delivery_receipts import make_receipt

        with self.transaction():
            row = self.one("SELECT * FROM posts WHERE id=?" + (" FOR UPDATE" if self.pg else ""), (post_id,))
            if not row or row["status"] != "published":
                return False
            receipt = make_receipt(row, remote, channel_id=channel_id, account_id=account_id, now=now)
            if receipt is None:
                return False
            evidence = json.loads(row["evidence_json"])
            if "delivery_receipt" in evidence:
                # Never overwrite a prior identity, even after a provider edit.
                return False
            evidence["delivery_receipt"] = receipt
            self.execute("UPDATE posts SET evidence_json=?,updated_at=? WHERE id=?",
                         (json.dumps(evidence, ensure_ascii=False), iso(now), post_id))
            return True

    def record_media_delivery(self, post_id, now, status):
        """Record a delivery receipt without changing the approved text or facts."""
        if status not in ("attached", "text_fallback"):
            raise ValueError("Invalid media delivery status")
        with self.transaction():
            row = self.one("SELECT evidence_json FROM posts WHERE id=?", (post_id,))
            if not row:
                return
            evidence = json.loads(row["evidence_json"])
            if not isinstance(evidence, dict) or not evidence.get("media"):
                return
            receipt = {"status": status}
            if status == "text_fallback":
                receipt["reason"] = "media_rejected"
            evidence["media_delivery"] = receipt
            self.execute(
                "UPDATE posts SET evidence_json=?,updated_at=? WHERE id=?",
                (json.dumps(evidence, ensure_ascii=False), iso(now), post_id),
            )

    def cooldown(self, provider, now):
        r = self.one("SELECT until_at FROM cooldowns WHERE provider=?", (provider,))
        return bool(r and r["until_at"] > iso(now))

    def defer(self, provider, now, seconds):
        self.execute(
            "INSERT INTO cooldowns VALUES(?,?) ON CONFLICT(provider) DO UPDATE SET until_at=CASE WHEN cooldowns.until_at < excluded.until_at THEN excluded.until_at ELSE cooldowns.until_at END",
            (provider, iso(now + timedelta(seconds=max(1, seconds)))),
        )

    def reserve_api(self, provider, stage, model, cost, now):
        call_id = str(uuid.uuid4())
        self.execute(
            "INSERT INTO api_usage(id,provider,stage,model,created_at,effective_usd,result) VALUES(?,?,?,?,?,?,?)",
            (call_id, provider, stage, model, iso(now), cost, "reserved"),
        )
        return call_id

    def charge_api(self, call_id, cost, inputs, outputs, result):
        self.execute(
            "UPDATE api_usage SET effective_usd=?,input_tokens=?,output_tokens=?,result=? WHERE id=?",
            (cost, inputs, outputs, result, call_id),
        )

    def api_total(self, provider, cutoff):
        return self.one(
            "SELECT COALESCE(SUM(effective_usd),0) AS cost,COUNT(*) AS calls FROM api_usage WHERE provider=? AND created_at>=?",
            (provider, iso(cutoff)),
        )

    def prune(self, now, retention):
        # Keep posts/topics/URL identities for permanent dedup; drop bulky source bodies.
        self.execute(
            "UPDATE news SET summary='' WHERE published_at<? AND summary<>''",
            (iso(now - timedelta(days=retention["news_days"])),),
        )
        cutoff = iso(now - timedelta(days=retention["runs_days"]))
        # Only explicitly successful, settled runs are disposable. Unknown/new
        # statuses, errors and runs with unresolved deliveries retain their audit
        # evidence. Events are bounded at insertion and remain append-only.
        self.execute(
            "DELETE FROM runs WHERE started_at<? "
            "AND status IN ('complete','dry_run_complete','preflight_complete','duplicate_task_skipped') "
            "AND error IS NULL AND NOT EXISTS (SELECT 1 FROM posts "
            "WHERE posts.run_id=runs.id AND posts.status IN ('ready','sending','uncertain','queued','failed'))",
            (cutoff,),
        )
        self.execute(
            "DELETE FROM content_jobs WHERE updated_at<? AND status IN ('complete','discarded') AND failures=0",
            (cutoff,),
        )
        # Retain failed terminal job identity/counters without retaining old large
        # source bodies forever. Pending checkpoints must remain resumable.
        compacted = '{"retention":"expired_terminal_job_payload_removed"}'
        self.execute(
            "UPDATE content_jobs SET payload_json=? WHERE updated_at<? "
            "AND status IN ('complete','discarded') AND failures>0 AND payload_json<>?",
            (compacted, cutoff, compacted),
        )
        # api_usage is the permanent spend ledger, including settled charges and
        # unconfirmed reservations. Retention must never release budget or erase
        # evidence needed for provider reconciliation.
