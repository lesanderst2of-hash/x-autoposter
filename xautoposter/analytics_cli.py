"""Explicit operator entry points; no scheduler installation or production writes.

All mutations target xanalytics only. CSV/report commands never read API keys.
Network commands require --execute, reviewed options and existing credentials.
"""

import argparse
import json
import os
import re
from pathlib import Path
import sys
from urllib.parse import urlsplit

from .analytics import (
    AnalyticsError,
    Store,
    analyse,
    import_csv,
    utcnow,
    x_id_from_url,
    digest,
    identifier,
    stamp,
)
from .analytics_learning import ai_weekly, decide, propose, save_report, trial_brief
from .analytics_providers import BufferInsights, Options, XOfficial, sync
from .content_categories import CONTENT_TYPES


def cloud_store(url):
    from .postgres_session import connect_session
    from psycopg.rows import dict_row

    conn = connect_session(url)
    try:
        conn.row_factory = dict_row
        conn.execute("SET search_path TO xanalytics,pg_catalog")
        store = Store(conn, postgres=True)
        if store.rows("SELECT version FROM analytics_meta") != [{"version": 1}]:
            raise AnalyticsError("reviewed_analytics_migration_required")
        return store
    except BaseException:
        conn.close()
        raise


def inventory(store, publisher, account, now, *, apply=False, new_only=False):
    from .publication import publication_for
    from .content_categories import post_category

    if type(new_only) is not bool:
        raise AnalyticsError("invalid_inventory_mode")
    if new_only:
        # Runtime shares the publisher session. Filter before fetching source
        # bodies, so permanent publishing history never becomes an unbounded
        # round-trip loop while holding the publishing worker lock. A partially
        # registered row remains eligible after a crash between transactions.
        if (getattr(store, "conn", None) is not getattr(publisher, "conn", None)
                or store.postgres != publisher.pg):
            raise AnalyticsError("incremental_inventory_shared_connection_required")
        account = identifier(account)
        prefix = "xanalytics." if store.postgres else ""
        rows = publisher.rows(
            "SELECT p.*,t.label AS topic FROM posts p JOIN topics t ON t.id=p.topic_id "
            f"LEFT JOIN {prefix}analytics_posts a ON a.id=p.id AND a.account_id=? "
            "WHERE p.status='published' AND p.published_at IS NOT NULL AND "
            f"(a.id IS NULL OR (a.x_id IS NULL AND p.evidence_json LIKE ?) OR (SELECT COUNT(*) FROM {prefix}analytics_checkpoints c "
            "WHERE c.post_id=p.id AND c.provider IN ('buffer','x_official','csv') "
            "AND c.age_hours IN (24,72,168))<9) "
            "ORDER BY p.published_at,p.id LIMIT 200", (account, '%"delivery_receipt"%'),
        )
    else:
        rows = publisher.rows(
            "SELECT p.*,t.label AS topic FROM posts p JOIN topics t ON t.id=p.topic_id WHERE p.status='published' AND p.published_at IS NOT NULL ORDER BY p.published_at,p.id"
        )
    prepared = []
    omitted_source_urls = 0
    for row in rows:
        evidence = json.loads(row["evidence_json"])
        wire = publication_for(row, legacy_if_unpinned=True)
        # Editorial purpose was assigned before metrics existed. Actual native
        # quote format is checked separately; source IDs never identify our post.
        category = post_category(row, legacy_if_unpinned=True)
        from .delivery_receipts import read_receipt
        receipt = read_receipt(row, account, now=now)
        original_sources = [
            n["url"]
            for n in evidence.get("news", [])
            if isinstance(n, dict) and isinstance(n.get("url"), str)
        ]
        sources = []
        for url in original_sources:
            try:
                parsed = urlsplit(url)
                if (parsed.scheme != "https" or parsed.username or parsed.password
                        or parsed.query or parsed.fragment or not parsed.hostname
                        or "." not in parsed.hostname or len(url) > 2048):
                    raise ValueError
                sources.append(url)
            except ValueError:
                # Keep full URLs in the original publisher evidence. A query is
                # sometimes the resource identity, so never strip it to fit the
                # analytics schema's deliberately narrower source-link contract.
                omitted_source_urls += 1
        prepared.append(
            {
                "local_id": row["id"],
                "account_id": account,
                "buffer_id": row["buffer_id"],
                "text": wire["text"],
                "published_at": row["published_at"],
                "content_type": category["content_type"],
                "topic": row["topic"],
                "sources": sources,
                "publication_form": ("native_quote" if wire["quote_id"] else "standalone")
                if "publication" in evidence else "unknown",
                "quote_id": wire["quote_id"],
                "category_legacy": {"content_type": category["legacy_content_type"], "unknown": True}
                if category.get("legacy_category_unknown") else None,
                "copy_version": evidence.get("writing_version") or "text-sha256:" + row["text_hash"],
                "label_basis": category["label_basis"],
                "x_id": receipt["x_id"] if receipt else None,
                "identity_basis": "buffer_receipt" if receipt else "unresolved",
                "now": now,
            }
        )
    if apply:
        for row in prepared:
            old = store.rows("SELECT * FROM analytics_posts WHERE id=?", (row["local_id"],))
            if old:
                if (
                    old[0]["account_id"] != account
                    or old[0]["buffer_id"] != row["buffer_id"]
                    or old[0]["text_hash"] != digest(row["text"])
                    or old[0]["published_at"] != stamp(row["published_at"])
                ):
                    raise AnalyticsError("published_inventory_conflict")
            else:
                store.register(**row)
            if row["x_id"] is not None:
                store.bind_identity(row["local_id"], account, row["x_id"], "buffer_receipt")
            for provider in ("buffer", "x_official", "csv"):
                store.checkpoints(row["local_id"], provider)
    return {
        "published_rows": len(prepared),
        "mode": "registered" if apply else "preview",
        "actual_x_ids": "verified_receipts_or_explicit_owner_binding",
        "verified_receipts_in_batch": sum(row["x_id"] is not None for row in prepared),
        "api_calls": 0,
        "publisher_mutations": 0,
        "omitted_source_urls": omitted_source_urls,
        **({"new_only": True, "batch_limit": 200} if new_only else {}),
    }


def parser():
    p = argparse.ArgumentParser(description="帖子表现反馈：默认离线、建议模式，不发布内容")
    p.add_argument("--db", default="reports/analytics.db", help="独立离线数据库路径")
    p.add_argument("--cloud", action="store_true", help="使用现有 DATABASE_URL；不会安装迁移")
    p.add_argument("--account", required=True, help="本人 X 数字账号 ID")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("init-local")
    r = sub.add_parser("register")
    r.add_argument("file")
    r.add_argument("--apply", action="store_true")
    labels = sub.add_parser("label")
    labels.add_argument("--post-id", required=True)
    labels.add_argument(
        "--type",
        required=True,
        choices=[*CONTENT_TYPES, "other"],
    )
    labels.add_argument("--topic", required=True)
    labels.add_argument("--basis", required=True)
    labels.add_argument("--apply", action="store_true")
    b = sub.add_parser("bind")
    b.add_argument("--post-id", required=True)
    b.add_argument("--x-url", required=True)
    b.add_argument("--apply", action="store_true")
    i = sub.add_parser("inventory")
    i.add_argument("--publisher-db-env", default="DATABASE_URL")
    i.add_argument("--apply", action="store_true")
    c = sub.add_parser("collection", help="只读列出真实帖子与 72–96 小时采样窗口")
    c.add_argument("--days", type=int, default=28)
    c.add_argument("--limit", type=int, default=200)
    c = sub.add_parser("csv")
    c.add_argument("kind", choices=["posts", "account"])
    c.add_argument("file")
    c.add_argument("--apply", action="store_true")
    for command in ("analyse", "weekly"):
        a = sub.add_parser(command)
        a.add_argument("--provider", choices=["buffer", "x_official", "csv"], default="buffer")
        a.add_argument("--hours", type=int, choices=[24, 72, 168], default=24)
        a.add_argument("--days", type=int, default=28)
    a = sub.add_parser("sync")
    a.add_argument("--options", required=True)
    a.add_argument("--config", default="config/settings.json")
    a.add_argument("--execute", action="store_true")
    a.add_argument("--buffer-personal-insights-approved", action="store_true")
    a.add_argument("--private-x-metrics-approved", action="store_true")
    a = sub.add_parser("ai-weekly")
    a.add_argument("--report-id", required=True)
    a.add_argument("--approval-ref", required=True)
    a.add_argument("--ceiling-usd", required=True, type=float)
    a.add_argument("--config", default="config/settings.json")
    a.add_argument("--execute", action="store_true")
    a = sub.add_parser("propose")
    a.add_argument("--report-id", required=True)
    a.add_argument("file")
    a = sub.add_parser("strategy")
    a.add_argument("action", choices=["approve", "revoke"])
    a.add_argument("--strategy-id", required=True)
    a.add_argument("--approval-ref", required=True)
    a.add_argument("--expires-at")
    a = sub.add_parser("trial-brief")
    a.add_argument("--strategy-id", required=True)
    a = sub.add_parser("resolve-stop")
    a.add_argument("--operation-id", required=True)
    a.add_argument("--evidence", required=True)
    a = sub.add_parser("adaptive")
    a.add_argument("--provider", choices=["buffer", "x_official", "csv"], default="csv")
    a.add_argument("--config", default="config/settings.json")
    a.add_argument("--apply", action="store_true", help="保存样本充分后的比例供发布任务采用")
    return p


def run(args, store, now):
    cmd = args.command
    if cmd == "init-local":
        store.install_local()
        return {"installed": "local_only", "production_changed": False}
    if cmd == "register":
        data = json.loads(Path(args.file).read_text())
        data["account_id"] = args.account
        data["now"] = now
        if args.apply:
            result = store.register(**data)
            for provider in ("buffer", "x_official", "csv"):
                store.checkpoints(data["local_id"], provider)
            return {"registered": result}
        return {"mode": "preview", "post_id": data.get("local_id"), "api_calls": 0}
    if cmd == "label":
        if args.apply:
            return {
                "label_version": store.label(
                    args.post_id, args.account, args.type, args.topic, args.basis, now
                ),
                "production_changed": False,
            }
        return {
            "mode": "preview",
            "post_id": args.post_id,
            "content_type": args.type,
            "api_calls": 0,
        }
    if cmd == "bind":
        xid = x_id_from_url(args.x_url)
        if args.apply:
            store.bind_identity(args.post_id, args.account, xid, "owner_csv")
        return {
            "mode": "bound" if args.apply else "preview",
            "post_id": args.post_id,
            "x_id": xid,
            "verification": "owner_declared_not_api_verified",
        }
    if cmd == "inventory":
        from .database import Database

        db = Database(os.environ[args.publisher_db_env])
        try:
            return inventory(store, db, args.account, now, apply=args.apply)
        finally:
            db.close()
    if cmd == "csv":
        return import_csv(
            store, Path(args.file).read_bytes(), args.kind, args.account, now, apply=args.apply
        )
    if cmd == "collection":
        from .analytics_collection import collection_manifest

        return collection_manifest(store, args.account, now, days=args.days, limit=args.limit)
    if cmd == "analyse":
        return analyse(
            store, args.account, now, provider=args.provider, age_hours=args.hours, days=args.days
        )
    if cmd == "weekly":
        rid, report = save_report(
            store, args.account, now, provider=args.provider, age_hours=args.hours, days=args.days
        )
        return {"report_id": rid, "ai_calls": 0, "report": report}
    if cmd == "adaptive":
        from .adaptive_runtime import refresh_decision, runtime_options
        from .config import load

        settings = runtime_options(load(args.config))
        if args.apply and not settings["enabled"]:
            raise AnalyticsError("adaptive_content_disabled")
        return refresh_decision(
            store, args.account, now, provider=args.provider, options=settings["options"],
            refresh_hours=settings["refresh_hours"], apply=args.apply,
        )
    if cmd == "propose":
        return {
            "strategy_id": propose(
                store, args.report_id, json.loads(Path(args.file).read_text()), now
            ),
            "production_changed": False,
        }
    if cmd == "strategy":
        row = store.rows(
            "SELECT account_id FROM analytics_strategies WHERE id=?", (args.strategy_id,)
        )
        if not row or row[0]["account_id"] != args.account:
            raise AnalyticsError("strategy_account_mismatch")
        return decide(
            store, args.strategy_id, args.action, args.approval_ref, now, expires_at=args.expires_at
        )
    if cmd == "trial-brief":
        return trial_brief(store, args.strategy_id, args.account, now)
    if cmd == "resolve-stop":
        row = store.rows(
            "SELECT account_id FROM analytics_operations WHERE id=?", (args.operation_id,)
        )
        if not row or row[0]["account_id"] != args.account:
            raise AnalyticsError("operation_account_mismatch")
        store.resolve_stop(args.operation_id, args.evidence, now)
        return {"resolved": True, "checkpoint_reopened": False}
    if cmd in ("sync", "ai-weekly"):
        if not args.execute:
            raise AnalyticsError("explicit_execute_required")
        from .config import load
        from .database import Database
        from .transport import HTTP

        cfg = load(args.config)
        db = Database(os.environ["DATABASE_URL"])
        try:
            if cmd == "ai-weekly":
                from .ai import OpenAI

                row = store.rows(
                    "SELECT account_id FROM analytics_reports WHERE id=?", (args.report_id,)
                )
                if not row or row[0]["account_id"] != args.account:
                    raise AnalyticsError("report_account_mismatch")
                client = OpenAI(os.environ["OPENAI_API_KEY"], HTTP(timeout=120), db, cfg)
                return {
                    "strategy_id": ai_weekly(
                        store,
                        args.report_id,
                        client,
                        now,
                        approved=True,
                        approval_ref=args.approval_ref,
                        ceiling_usd=args.ceiling_usd,
                    ),
                    "production_changed": False,
                }
            options = Options(**json.loads(Path(args.options).read_text())).validate()
            if options.provider == "buffer":
                from .buffer import Buffer

                buffer = Buffer(
                    os.environ["BUFFER_API_KEY"],
                    os.environ["BUFFER_ORGANIZATION_ID"],
                    os.environ["BUFFER_CHANNEL_ID"],
                    HTTP(timeout=cfg["buffer"]["request_timeout_seconds"]),
                    db,
                    cfg,
                )
                provider = BufferInsights(
                    buffer,
                    personal_insights_approved=args.buffer_personal_insights_approved,
                    headroom=options.buffer_headroom,
                )
            else:
                provider = XOfficial(
                    os.environ["X_ANALYTICS_BEARER_TOKEN"],
                    HTTP(timeout=20),
                    db,
                    account_id=args.account,
                    approved=bool(options.approval_ref),
                    private_metrics_approved=args.private_x_metrics_approved,
                    per_call_reserved_usd=options.per_call_reserved_usd,
                    daily_calls=options.daily_calls,
                    daily_reserved_usd=options.daily_reserved_usd,
                )
            return sync(store, args.account, provider, options, now)
        finally:
            db.close()
    raise AnalyticsError("unsupported_command")


def main(argv=None):
    args = parser().parse_args(argv)
    store = None
    try:
        if args.cloud and args.command == "init-local":
            raise AnalyticsError("production_migration_never_implicit")
        if not args.cloud:
            path = Path(args.db)
            if args.command == "init-local":
                path.parent.mkdir(parents=True, exist_ok=True)
            elif not path.is_file():
                raise AnalyticsError("initialize_local_store_first")
            store = Store.local(path)
        else:
            store = cloud_store(os.environ["DATABASE_URL"])
        result = run(args, store, utcnow())
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
        return 0
    except Exception as error:
        # Never echo a connection string, CSV row, key or provider exception.
        print(
            json.dumps(
                {
                    "error": str(error)
                    if isinstance(error, AnalyticsError)
                    and re.fullmatch(r"[a-z_]{1,80}", str(error))
                    else "analytics_operation_stopped",
                    "notice": "核对配置、权限和私有操作记录；不要盲目重试。",
                },
                ensure_ascii=False,
            )
        )
        return 1
    finally:
        if store:
            store.conn.close()


if __name__ == "__main__":
    sys.exit(main())
