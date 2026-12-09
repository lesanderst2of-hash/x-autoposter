import argparse
import json
import logging
import os
import tempfile
from datetime import timedelta
from pathlib import Path

from .ai import OpenAI
from .buffer import Buffer
from .collectors import Collector
from .config import load, require_editorial
from .database import Database
from .demo import FixtureAI, FixtureBuffer, FixtureCollector
from .pipeline import Pipeline
from .planning import PROFILES, SCENARIOS, NoNetwork, estimate, profile_config, simulate
from .local_proxy import openai_http
from .scheduling import counts_by_day
from .security import atomic_write, redact
from .transport import HTTP
from .util import now_utc, parse_date, safe_error

# Generation can take longer than a Buffer/feed read. Keep its transport separate;
# do not change retry rules, output limits, or the content checkpoint fingerprint.
AI_REQUEST_TIMEOUT_SECONDS = 120


def read_env(path=".env"):
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep or not key.strip().replace("_", "").isalnum():
            raise ValueError("Invalid .env line")
        os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def env(name):
    value = os.environ.get(name, "")
    if not value:
        raise ValueError("Missing required variable: " + name)
    return value


def publisher(cfg, db, http, discovery=False):
    return Buffer(
        env("BUFFER_API_KEY"),
        os.environ.get("BUFFER_ORGANIZATION_ID", "")
        if discovery
        else env("BUFFER_ORGANIZATION_ID"),
        os.environ.get("BUFFER_CHANNEL_ID", "") if discovery else env("BUFFER_CHANNEL_ID"),
        http,
        db,
        cfg,
        clock=now_utc,
    )


def output(result, filename=None):
    data = json.dumps(result, indent=2, ensure_ascii=False)
    print(data)
    if filename:
        Path(filename).parent.mkdir(parents=True, exist_ok=True)
        atomic_write(filename, data + "\n")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("```json\n" + data + "\n```\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Official-API, text-only X autoposter")
    parser.add_argument("--config", default="config/settings.json")
    subs = parser.add_subparsers(dest="command", required=True)
    ui = subs.add_parser("ui", help="本机中文控制台：免费演练与真实备选预览，不执行发布")
    ui.add_argument("--port", type=int, default=8787)
    ui.add_argument("--auto-port", action="store_true", help="Try the next 9 loopback ports if busy")
    ui.add_argument("--open-browser", action="store_true", help="Open this local console in a browser")
    doctor = subs.add_parser("doctor", help="Offline environment checks; no keys, DNS or APIs")
    doctor.add_argument("--report", default="reports/doctor.json")
    connect_ai = subs.add_parser("connect-ai", help="Hidden terminal key input; read-only OpenAI verification and private .env save")
    connect_ai.add_argument("--report", default="reports/ai-connection.json")
    check_ai = subs.add_parser("check-ai", help="Verify OpenAI only; no Buffer or production database")
    check_ai.add_argument("--paid", action="store_true", help="One small Responses test; monetary limits follow the project budget switch")
    check_ai.add_argument("--report", default="reports/ai-check.json")
    diagnose_ai = subs.add_parser("diagnose-ai", help="Keyless HTTPS and directory checks; no .env reads, generation or account authentication")
    diagnose_ai.add_argument("--report", default="reports/ai-network.json")
    for command in (connect_ai, check_ai, diagnose_ai):
        network = command.add_mutually_exclusive_group()
        network.add_argument("--proxy-port", type=int, help="Local HTTP proxy on 127.0.0.1; Mac otherwise uses its enabled system HTTPS proxy")
        network.add_argument("--direct", action="store_true", help="Explicitly bypass local proxy for direct-path diagnosis")
    demo = subs.add_parser("demo", help="Offline synthetic dry-run; no keys/network/spend")
    demo.add_argument("--report", default="reports/dry-run.json")
    plan = subs.add_parser("plan", help="Account-free cost and schedule estimate")
    plan.add_argument("--profile", choices=["current", *PROFILES], default="current")
    plan.add_argument("--input-tokens", type=int, default=30000)
    plan.add_argument("--output-tokens", type=int, default=4000)
    plan.add_argument("--report", default="reports/plan.json")
    track_x = subs.add_parser("track-x", help="华语X热点追踪：默认只读本机报告；--paid 才可调用X读取API")
    track_x.add_argument("--paid", action="store_true", help="允许按X账号费率读取公开帖子；还需启用配置和运行开关")
    track_x.add_argument("--report", default="reports/x-trends.json")
    subs.add_parser("x-reader-check", help="X读取环境检查；不调用X、不读取浏览器、不使用AI或Buffer")
    x_preview = subs.add_parser("x-collect-preview", help="纯采集预览；默认只看本机报告")
    x_preview.add_argument("--live-read", action="store_true", help="明确触发一次有限X只读采集，不启用定时或发帖")
    x_cloud = subs.add_parser("track-x-agent-reach", help="独立云端只读追踪；配置与运行开关均默认关闭")
    x_cloud.add_argument("--live-read", action="store_true", help="采集需两重开关和显式X登录态；不触发AI/Buffer")
    x_cloud.add_argument("--collection-only-profile", action="store_true",
                         help="仅在内存生成独立云端采集配置；仍需运行开关与live-read，不修改主配置或发帖来源")
    simulation = subs.add_parser("simulate", help="Offline multi-day transport/failure simulation")
    simulation.add_argument("--profile", choices=["current", *PROFILES], default="current")
    simulation.add_argument("--scenario", choices=SCENARIOS, default="normal")
    simulation.add_argument("--days", type=int, default=7)
    simulation.add_argument("--report", default="reports/simulation.json")
    run = subs.add_parser("run")
    run.add_argument(
        "--dry-run",
        action="store_true",
        help="Real RSS + paid OpenAI; isolated temporary DB; NO Buffer access",
    )
    run.add_argument("--report", default="reports/run.json")
    run.add_argument('--manual-only', action='store_true', help='只处理逐条人工确认的原帖，不构造或调用模型客户端；仍受原发布开关、暂停、预算与排期约束')
    run.add_argument('--inventory-only', action='store_true', help='仅消费已审核库存和对账；不采集、不生成、不构造模型客户端')
    subs.add_parser("init-db")
    subs.add_parser("migrate-db", help="Additive schema upgrade; preserves history/pause state")
    subs.add_parser(
        "preflight",
        help="Read-only Buffer and DB connectivity/schema checks; no OpenAI billing",
    )
    subs.add_parser("status")
    studio = subs.add_parser("content-workbench", help="私有聊天工作台：冻结已有来源或显式读取一次公开来源；不调用模型、不发帖")
    studio.add_argument("action", choices=("status", "export", "prepare-chat"))
    studio.add_argument("--news-id", action="append", default=None,
                        help="只把指定的已采集来源封存为待聊天选题资料")
    studio.add_argument("--source-id", default=None,
                        help="本次单独读取一个已配置的公开 RSS/JSON 来源，不改来源开关")
    studio.add_argument("--read-public-once", action="store_true",
                        help="明确允许上面的一个无凭据公开 GET；不重试、不调用模型")
    studio.add_argument("--report", default="reports/content-workbench.json")
    subs.add_parser(
        "pause",
        help="Stop new submissions; also pause queue in Buffer UI for immediate publishing stop",
    )
    subs.add_parser(
        "resume",
        help="Does not clear ambiguous records; reconciliation can pause again",
    )
    resolve = subs.add_parser(
        "resolve-post",
        help="Bind an uncertain record to an inspected Buffer post ID; read-only provider call",
    )
    resolve.add_argument("--post-id", required=True)
    resolve.add_argument("--buffer-id", required=True)
    discard = subs.add_parser(
        "discard-post",
        help="Cancel a local uncertain record after operator checks all Buffer views; never resends",
    )
    discard.add_argument("--post-id", required=True)
    discard.add_argument("--inspected-buffer", action="store_true", required=True)
    immediate = subs.add_parser(
        "publish-now",
        help="把一条已接受库存或已在 Buffer 排队的帖子交给生产执行器立即发布；本命令不调用 Buffer",
    )
    immediate.add_argument("--post-id", required=True, help="本地库存 id，或已接受到唯一库存行的 GitHub 发帖箱 UUID")
    immediate.add_argument("--actor", required=True, help="写入审计的操作者身份，例如所有者邮箱")
    discover = subs.add_parser("discover-buffer")
    discover.add_argument("--organization", default="")
    args = parser.parse_args(argv)
    if args.command == 'run' and args.manual_only and args.dry_run:
        parser.error('--manual-only cannot be combined with the legacy paid-model dry-run')
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    db = None
    try:
        if args.command == "content-workbench":
            from .content_workbench import Store, enabled, export_existing_briefs

            if args.action != "prepare-chat" and (args.news_id or args.source_id or args.read_public_once):
                raise ValueError("Source options require prepare-chat")
            if args.action == "prepare-chat" and (bool(args.source_id) != args.read_public_once
                                                   or args.source_id and args.news_id):
                raise ValueError("Use one explicit public source or existing news IDs")

            # Fail closed before reading credentials or opening any database.
            if not enabled():
                output({"status": "disabled", "ai_calls": 0, "collection_calls": 0}, args.report)
                return 0
            read_env()
            cfg, now = load(args.config), now_utc()
            central_prepare = args.action == "prepare-chat" and (
                os.environ.get("CENTRAL_CONTROL_ENABLED") == "true"
                or bool(os.environ.get("CENTRAL_WORKER_DATABASE_URL")))
            db = Database(env("CENTRAL_WORKER_DATABASE_URL" if central_prepare else "DATABASE_URL"))
            if central_prepare:
                from .central_runtime import validate_worker_role

                if not db.pg:
                    raise ValueError("Central source preparation requires a PostgreSQL worker LOGIN")
                validate_worker_role(db)
            if args.action == "status":
                store = Store(db)
                rows = db.rows(f'SELECT status,COUNT(*) AS count FROM {store.table("drafts")} GROUP BY status')
                output({"status": "available", "counts": {r['status']: r['count'] for r in rows},
                        "ai_calls": 0, "collection_calls": 0}, args.report)
            else:
                with db.lock() as acquired:
                    if not acquired:
                        output({"status": "worker_active", "ai_calls": 0}, args.report)
                        return 1
                    pipeline = Pipeline(cfg, db, None, None, None, None)
                    if args.action == "prepare-chat":
                        from .chat_selection import prepare_chat_sources

                        result = prepare_chat_sources(pipeline, now, news_ids=args.news_id,
                            source_id=args.source_id, read_public_once=args.read_public_once,
                            http=HTTP(timeout=25) if args.source_id else None)
                        output(result, args.report)
                    else:
                        output(export_existing_briefs(pipeline, now), args.report)
            return 0
        if args.command == "ui":
            from .dashboard import serve

            serve(args.config, args.port, auto_port=args.auto_port, open_browser=args.open_browser)
            return 0
        if args.command == "doctor":
            from .doctor import diagnose

            result = diagnose(args.config)
            output(result, args.report)
            return 0 if result["offline_ready"] else 2
        if args.command in ("x-reader-check", "x-collect-preview", "track-x-agent-reach"):
            from .agent_reach_x import ReadOnlyXBackend
            from .x_cli_tracking import public_cli_report, run_cli_tracking
            from .x_reader_config import read_credentials
            from .x_trends import validate_tracker
            from .x_reader_preview import (
                collect_preview, preview_config, reader_diagnostic, reader_overview,
                report_directory, status_summary,
            )
            try:
                cfg = load(args.config)
                config_path = Path(args.config).absolute()
                root = config_path.parent.parent if config_path.parent.name == "config" else config_path.parent
                now = now_utc()
                if args.command == "x-reader-check":
                    output(reader_diagnostic(cfg, root))
                    return 0
                if args.command == "track-x-agent-reach" and args.collection_only_profile:
                    from .x_policy import collection_only_profile
                    cfg = collection_only_profile(cfg)
                settings = validate_tracker(cfg.get("x_tracking"))
                if args.command == "x-collect-preview":
                    if args.live_read:
                        report, attempt = collect_preview(cfg, root, now)
                        shown = public_cli_report(report, preview_config(cfg), now_utc(), latest_attempt=attempt)
                    else:
                        shown = reader_overview(cfg, root, now)
                    output(status_summary(shown))
                    return 0 if not args.live_read or shown["status"] in ("sampled", "cooldown_active") else 2
                if (not args.live_read or not settings["enabled"]
                        or settings["backend"] != "agent_reach"
                        or os.environ.get("X_AGENT_REACH_ENABLED", "false") != "true"):
                    output({"status": "collection_gate_disabled", "x_read_calls_this_execution": 0,
                            "ai_calls": 0, "publication_calls": 0, "production_database_accessed": False})
                    return 0
                try:
                    credentials = read_credentials(root)
                except (ValueError, OSError, UnicodeError):
                    credentials = {}
                options = settings["agent_reach"]
                reader = ReadOnlyXBackend(credentials=credentials, reader=options["reader"],
                                         timeout_seconds=options["timeout_seconds"], max_requests=options["max_requests"])
                db = Database(env("DATABASE_URL"))
                report = run_cli_tracking(cfg, db, reader, now,
                                          run_id=os.environ.get("GITHUB_RUN_ID"))
                directory = report_directory(root, create=True)
                atomic_write(directory / "x-agent-reach-run.json",
                             json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
                summary = status_summary(public_cli_report(report, cfg, now_utc()))
                summary["production_database_accessed"] = True
                output(summary)
                return 0 if report["status"] in ("sampled", "concurrent_run_skipped", "duplicate_sample_skipped", "cooldown_active") else 2
            except Exception:
                output({"status": "failed", "reason": "local_configuration_or_storage_error",
                        "ai_calls": 0, "publication_calls": 0})
                return 2
        if args.command == "track-x":
            from .x_trends import MAX_REPORT_BYTES, collect_sample, public_report, run_tracking, validate_tracker
            from .x_tracker_connection import validate_token

            cfg, now = load(args.config), now_utc()
            settings = validate_tracker(cfg.get("x_tracking"))
            if settings["backend"] != "official_api":
                output({"status": "wrong_read_entrypoint", "message": "请使用独立的 track-x-agent-reach 入口。",
                        "x_read_calls_this_execution": 0, "ai_calls": 0, "publication_calls": 0})
                return 2
            path = Path(args.report)
            if not args.paid or not settings["enabled"]:
                saved = None
                if settings["enabled"] and path.exists():
                    if path.is_symlink() or path.parent.is_symlink() or path.stat().st_size > MAX_REPORT_BYTES:
                        raise ValueError("Invalid X report path")
                    saved = json.loads(path.read_text(encoding="utf-8"))
                shown = public_report(saved, cfg, now)
                output({"status": shown["status"], "scope": shown["scope"],
                        "sample_count": shown["sample_count"], "x_read_calls_this_execution": 0,
                        "ai_calls": 0, "publication_calls": 0,
                        "message": "读取未启用；本命令没有读取凭据或调用接口。" if not settings["enabled"]
                        else "只查看已保存的报告；本命令没有读取凭据或调用接口。"})
                return 0
            read_env()
            if os.environ.get("X_TRACKER_ENABLED", "false").lower() != "true":
                output({"status": "runtime_gate_disabled", "x_read_calls_this_execution": 0})
                return 0
            token = os.environ.get("SOURCE_X_BEARER_TOKEN", "")
            if token:
                validate_token(token)
                db = Database(env("DATABASE_URL"))
                result = run_tracking(cfg, db, HTTP(timeout=25), token, now,
                                      run_id=os.environ.get("GITHUB_RUN_ID"))
            else:
                result = collect_sample(cfg, None, "", now)
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(path, json.dumps(result, ensure_ascii=False, indent=2) + "\n")
            shown = public_report(result, cfg, now)
            # Public originals stay in the downloadable report, not workflow logs.
            output({key: shown[key] for key in ("status", "scope", "observed_at", "sample_count",
                    "sample_author_count", "requests_attempted", "requests_completed",
                    "requested_resource_bounds", "resources_returned", "reason")})
            return 0 if result["status"] in ("sampled", "concurrent_run_skipped", "duplicate_sample_skipped") else 2
        if args.command in ("connect-ai", "check-ai", "diagnose-ai"):
            from .ai_connection import check, connect, diagnose

            cfg = load(args.config)
            network = {"proxy_port": args.proxy_port, "direct": args.direct}
            if args.command == "connect-ai":
                result = connect(cfg, **network)
            elif args.command == "diagnose-ai":
                result = diagnose(cfg, **network)
            else:
                result = check(cfg, paid=args.paid, **network)
            output(result, args.report)
            return 0 if result["status"] in ("connected_readonly", "verified_readonly", "verified_inference", "https_reachable") else 1
        if args.command not in ("demo", "plan", "simulate"):
            read_env()
        cfg, now = load(args.config), now_utc()
        if args.command in ("plan", "simulate"):
            cfg = profile_config(cfg, args.profile)
            if args.command == "plan":
                if args.input_tokens < 0 or args.output_tokens < 0:
                    raise ValueError("Token estimate must be nonnegative")
                result = estimate(
                    cfg, input_tokens=args.input_tokens, output_tokens=args.output_tokens
                )
            else:
                result = simulate(cfg, days=args.days, scenario=args.scenario)
            output(result, args.report)
            return 0
        http = (
            NoNetwork()
            if args.command == "demo"
            else HTTP(timeout=cfg["buffer"]["request_timeout_seconds"])
        )
        if args.command == "demo" or (args.command == "run" and args.dry_run):
            with tempfile.TemporaryDirectory(prefix="xautoposter-") as folder:
                db = Database("sqlite:///" + folder + "/isolated.db", initialize=True)
                db.set_paused(False, "isolated dry-run", now)
                if args.command == "demo":
                    cfg["sources"] = []  # Synthetic demo cannot read enabled live sources.
                    c, ai = FixtureCollector(), FixtureAI(cfg["editorial"]["language"])
                else:
                    require_editorial(cfg)
                    # Paid previews share the production spend ledger, but isolated content history.
                    ledger = Database(env("DATABASE_URL"))
                    try:
                        with ledger.lock() as acquired:
                            if not acquired:
                                raise ValueError("Worker active; wait before paid preview")
                            c, ai = (
                                Collector(http, cfg),
                                OpenAI(env("OPENAI_API_KEY"), openai_http(timeout=AI_REQUEST_TIMEOUT_SECONDS), ledger, cfg, clock=now_utc),
                            )
                            result = Pipeline(cfg, db, c, ai, FixtureBuffer(), http).run(
                                now, dry_run=True
                            )
                    finally:
                        ledger.close()
                    output(result, args.report)
                    db.close()
                    db = None
                    return 1 if result["status"] in ("paused", "deferred") else 0
                result = Pipeline(cfg, db, c, ai, FixtureBuffer(), http).run(now, dry_run=True)
                output(result, args.report)
                db.close()
                db = None
                return 0
        if args.command == "discover-buffer":
            with tempfile.TemporaryDirectory(prefix="buffer-discovery-") as folder:
                db = Database("sqlite:///" + folder + "/discovery.db", initialize=True)
                b = publisher(cfg, db, http, discovery=True)
                output(b.channels(args.organization, now) if args.organization else b.discover(now))
                db.close()
                db = None
                return 0
        if args.command == "run" and os.environ.get("AUTOPOST_ENABLED", "false").lower() != "true":
            output({"status": "runtime_gate_disabled"}, args.report)
            return 0
        if args.command in ("init-db", "migrate-db"):
            db = Database(env("DATABASE_URL"))
            with db.lock() as acquired:
                if not acquired:
                    raise ValueError("Worker active; wait before schema migration")
                if db.pg:
                    db.execute("CREATE SCHEMA IF NOT EXISTS xautoposter")
                db.initialize()
        else:
            db = Database(env("DATABASE_URL"))
        if (
            args.command in ("run", "preflight")
            and db.one("SELECT MAX(version) AS v FROM schema_version")["v"] != 2
        ):
            raise ValueError("Schema upgrade required: run migrate-db before the worker")
        if args.command in ("pause", "resume"):
            with db.lock() as acquired:
                # Pause intentionally may run outside worker lock: worker reloads before every submit.
                if args.command == "resume" and not acquired:
                    raise ValueError("Worker active; wait before resuming")
                db.set_paused(args.command == "pause", "operator command", now)
            output(db.paused())
        elif args.command in ("resolve-post", "discard-post"):
            with db.lock() as acquired:
                if not acquired:
                    raise ValueError("Worker active; wait before resolving records")
                local = db.one("SELECT * FROM posts WHERE id=?", (args.post_id,))
                if not local or local["status"] not in ("uncertain", "sending"):
                    raise ValueError("Record must be uncertain/sending")
                if args.command == "discard-post":
                    db.update_post(
                        local["id"],
                        now,
                        status="cancelled",
                        error="Operator inspected Buffer; local record retired without resend",
                    )
                else:
                    b = publisher(cfg, db, http)
                    remote = b.get_post(args.buffer_id, now)
                    if remote["channelId"] != b.channel or remote["text"] != local["text"]:
                        raise ValueError("Buffer channel/text differs; binding refused")
                    if parse_date(remote.get("dueAt")) != parse_date(local.get("due_at")):
                        raise ValueError("Buffer due time differs; binding refused")
                    Pipeline(cfg, db, None, None, b, http).apply_remote(local, remote, now)
                output({"post_id": local["id"], "resolved": True, "control": db.paused()})
        elif args.command in ("init-db", "migrate-db"):
            output({"initialized": True, "control": db.paused()})
        elif args.command == "publish-now":
            if os.environ.get("CENTRAL_CONTROL_ENABLED") != "true":
                output({"status": "central_control_disabled", "buffer_calls": 0,
                        "notice": "立即发布只写入中央任务，由已启用中央控制的生产执行器调用 Buffer。"})
                return 1
            from .central_control import CentralControlError, Store
            import uuid as _uuid
            store = Store(db)
            try:
                state = store.config_state()
                if state["status"] != "applied" or not state["applied_version"]:
                    output({"status": "configuration_not_applied", "buffer_calls": 0})
                    return 1
                receipt = store.enqueue_task(
                    kind="publish_now", payload={"post_id": args.post_id},
                    operation_id=str(_uuid.uuid4()), now=now, actor=args.actor,
                    config_version=state["applied_version"], max_attempts=1)
            except CentralControlError as error:
                output({"status": error.code, "buffer_calls": 0})
                return 1
            output({**receipt, "status": "queued", "executor": "central_publisher_worker",
                    "buffer_calls": 0,
                    "notice": "任务已写入审计，等待生产执行器。本命令没有调用 Buffer。暂停、发布总开关和 Buffer 队列暂停仍会阻止实际发出。"})
        elif args.command == "status":
            output(
                {
                    "control": db.paused(),
                    "post_counts": db.rows(
                        "SELECT status,COUNT(*) AS count FROM posts GROUP BY status"
                    ),
                    "counts_in_configured_timezone": counts_by_day(db, [], cfg),
                    "openai_month_to_date": db.api_total(
                        "openai", now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
                    ),
                    "buffer_rolling_30_days": db.api_total("buffer", now - timedelta(days=30)),
                    "latest_runs": db.rows("SELECT * FROM runs ORDER BY started_at DESC LIMIT 5"),
                    "content_checkpoints": db.rows(
                        "SELECT status,COUNT(*) AS count FROM content_jobs GROUP BY status"
                    ),
                }
            )
        elif args.command == "preflight":
            b = publisher(cfg, db, http)
            with db.lock() as acquired:
                if not acquired:
                    raise ValueError("Worker active; preflight cannot reserve API budget")
                snapshot = b.snapshot(now, now)
                require_editorial(cfg)
                if snapshot["channel"]["timezone"] != cfg["schedule"]["timezone"]:
                    raise ValueError("Configure Buffer channel timezone to match schedule.timezone")
                output(
                    {
                        "database": "connected",
                        "schema": db.one("SELECT MAX(version) AS version FROM schema_version"),
                        "buffer_channel": snapshot["channel"],
                        "queue_size": len(snapshot["queue"]),
                        "posting_limits": b.daily_limits(now, now),
                        "openai_key_present": bool(os.environ.get("OPENAI_API_KEY")),
                        "control": db.paused(),
                        "live_posting_tested": False,
                    }
                )
        elif args.command == "run":
            if os.environ.get("AUTOPOST_ENABLED", "false").lower() != "true":
                output({"status": "runtime_gate_disabled"}, args.report)
                return 0
            require_editorial(cfg)
            from .adaptive_runtime import strategy_loader
            from .feedback_runtime import feedback_loader

            b = publisher(cfg, db, http)
            result = Pipeline(
                cfg,
                db,
                None if args.inventory_only else Collector(http, cfg),
                None if args.manual_only or args.inventory_only else OpenAI(env("OPENAI_API_KEY"), openai_http(timeout=AI_REQUEST_TIMEOUT_SECONDS), db, cfg, clock=now_utc),
                b,
                http,
                clock=now_utc,
                strategy_loader=None if args.manual_only or args.inventory_only else strategy_loader(cfg, db),
                feedback_loader=None if args.manual_only or args.inventory_only else feedback_loader(cfg, db, b),
            ).run(now, run_id=os.environ.get("GITHUB_RUN_ID"), enabled=True, manual_only=args.manual_only, inventory_only=args.inventory_only)
            output(result, args.report)
            return 1 if result["status"] in ("paused", "deferred") else 0
        return 0
    except Exception as ex:
        logging.error("command_failed %s", safe_error(ex))
        # Validation messages are safe because our own validation never includes secret values.
        if isinstance(ex, (ValueError, KeyError, FileNotFoundError)):
            logging.error("setup_detail %s", redact(str(ex)))
        return 1
    finally:
        if db:
            db.close()
