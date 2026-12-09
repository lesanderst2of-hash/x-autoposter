"""Scheduled publishing-health diagnostics with read-only provider requests.

The monitor never creates, edits, or retries a post. Buffer channel diagnostics
use the existing shared API request/usage ledger, so an independent monitor
cannot bypass the publisher's quota or rate-limit cooldown.
"""

import argparse
import json
import os
import re
from datetime import timedelta
from pathlib import Path

from .ai import BudgetExceeded
from .buffer import Buffer
from .config import load
from .database import Database
from .production_config import build_production_config
from .transport import HTTP, RemoteError
from .util import iso, now_utc, parse_date


# All externally visible diagnostics use fixed, operator-reviewed text and codes.
# Tuple: severity, subsystem, explanation, suggested operator action.
CHECKS = {
    "configuration_invalid": ("critical", "configuration", "生产配置无法读取或验证", "检查配置文件及生产配置构建；不要修改审核门槛。"),
    "runtime_disabled": ("warning", "schedule", "正式发帖开关关闭", "核对 AUTOPOST_ENABLED 是否有意关闭。"),
    "database_url_missing": ("critical", "database", "缺少生产数据库连接配置", "核对运行环境的 DATABASE_URL 配置。"),
    "database_unavailable": ("critical", "database", "生产数据库读取失败或缺少必要表", "检查 Supabase 状态、连接、权限及 schema；不要清空数据。"),
    "schema_outdated": ("critical", "database", "生产数据库 schema 版本不符", "先在只读状态下核对迁移方案，不要自动运行 DDL。"),
    "run_diagnostics_invalid": ("warning", "monitor", "任务阶段记录格式异常", "核对运行摘要；不要当作数据库连接中断。"),
    "operator_paused": ("warning", "control", "生产新帖提交处于暂停状态", "核对是否为操作者主动暂停；Buffer 已排期需另行查看。"),
    "worker_missing": ("critical", "schedule", "数据库尚无成功启动的发帖工作任务", "检查 Autopost 工作流、AUTOPOST_ENABLED 和数据库连接。"),
    "worker_overdue": ("critical", "schedule", "正式发帖任务超过预期运行间隔", "检查定时器是否暂停、跳过或延迟。"),
    "worker_stuck": ("critical", "schedule", "最近正式发帖任务停留在运行状态过久", "检查任务超时、运行日志及运行锁。"),
    "worker_failed": ("critical", "schedule", "最近正式发帖任务失败或暂缓", "在 Actions 中查看对应任务和阶段诊断，不要盲目重新发帖。"),
    "worker_capacity_limited": ("warning", "buffer", "最近任务受队列容量或请求额度限制", "核对 Buffer 队列与共享额度。"),
    "generation_deferred": ("critical", "ai", "最新任务在 AI 生成阶段中断", "核对 generation_stage、generation_error_code 和 AI 请求账本。"),
    "ai_budget_limited": ("warning", "ai", "AI 预算或冷却机制阻止新内容生成", "核对预算开关、限流冷却和请求账本，不要清账。"),
    "ai_reservation_unknown": ("warning", "ai", "存在长时间未确认用量的 AI 请求预留", "在模型提供方账单确认后人工对账；绝不自动重试未知请求。"),
    "source_all_unavailable": ("critical", "sources", "最新任务所有已探测素材来源均不可用", "查看来源诊断和 RSS/X 采集运行，不要伪造热度或文章。"),
    "source_partial_unavailable": ("warning", "sources", "最新任务有部分素材来源读取失败", "查看对应任务的 source_diagnostics；仍可使用其他有效来源。"),
    "x_sampler_disabled": ("warning", "x_collector", "生产 X 素材接入已启用，但独立采集开关关闭", "核对 X_AGENT_REACH_ENABLED 和只读采集设置；RSS 可继续运行。"),
    "x_sampler_missing": ("warning", "x_collector", "没有查到 X 独立采集运行记录", "核对 Agent Reach 独立工作流。"),
    "x_sampler_failed": ("warning", "x_collector", "最近一轮 X 独立采集未成功", "检查 X 只读采集的有界错误报告，不要自动反复登录。"),
    "x_sampler_stale": ("warning", "x_collector", "最近 X 采集超过预期运行间隔", "检查定时采集和凭据；过期快照不得用于发帖。"),
    "x_snapshot_unusable": ("warning", "x_collector", "X 采集成功但快照不满足正式选题条件", "核对采集状态及三小时时效；RSS 仍可独立使用。"),
    "delivery_uncertain": ("critical", "buffer", "存在发送中或结果未知的帖子", "逐条在 Buffer 核对 queued/sent/error；绝不可自动再次创建。"),
    "delivery_failed": ("critical", "buffer", "本地账本存在 Buffer 投递失败记录", "核对对应 Buffer 频道和失败记录，不要删除去重证据。"),
    "queue_reconciliation_late": ("warning", "buffer", "有超过八小时未对账的已排期记录", "只读核对 Buffer 与 X；数据库 queued 不等于 X 尚未发布。"),
    "inventory_empty_18h": ("warning", "editorial", "十八小时没有新提交且无待发布库存", "检查选题、审核拒稿、模型网络与排期；低分少发本身不算故障。"),
    "buffer_probe_credentials_missing": ("warning", "buffer", "没有足够的 Buffer 只读检查凭据", "核对 Buffer Secret 和组织/频道 Variable。"),
    "buffer_auth_rejected": ("critical", "buffer", "Buffer 只读接口拒绝认证", "检查 Buffer 授权、频道与令牌有效性。"),
    "buffer_probe_rate_limited": ("warning", "buffer", "Buffer 只读核查遇到限流或共享请求额度不足", "核对额度和冷却，不能绕过发布请求限制。"),
    "buffer_probe_unavailable": ("warning", "buffer", "Buffer 只读检查暂时不可用", "核对网络/提供方状态；不把未验证状态误认作频道正常。"),
    "buffer_identity_mismatch": ("critical", "buffer", "Buffer 返回的频道身份与配置不符", "核对组织、X 频道及配置；暂停人工变更前勿触发新帖子。"),
    "buffer_channel_paused": ("critical", "buffer", "Buffer X 频道自身已暂停队列", "在 Buffer 控制台核对暂停原因及已有排期。"),
    "buffer_channel_disconnected": ("critical", "buffer", "Buffer X 频道连接已断开或被锁定", "在 Buffer 重新确认频道连接及账户授权。"),
    "buffer_timezone_mismatch": ("critical", "buffer", "Buffer 频道时区与生产排期不一致", "核对 Buffer 频道时区并与 schedule.timezone 对齐。"),
    "monitor_report_missing": ("critical", "monitor", "健康巡检没有产生可信的报告", "检查监控工作流自身的日志及读取权限。"),
}
ORDER = {"ok": 0, "warning": 1, "critical": 2}
ALLOWED_STAGES = {"collect", "rank", "compose", "draft_check", "audit", "persist"}
ALLOWED_OUTCOMES = {
    "generated", "not_attempted", "audit_rejected", "no_fresh_candidates",
    "no_eligible_topics", "no_drafts_returned", "draft_checks_rejected",
    "post_not_saved", "generation_deferred", "model_output_deferred",
    "ai_budget_limited", "configuration_or_credentials_rejected",
    "x_snapshot_invalidated", "no_generation_capacity", "generation_in_progress",
}
# Stored timestamps have second precision. A tied success cannot prove that a
# failed attempt recovered; retain the failure until a strictly later success.
WORKER_RECENCY = (
    " ORDER BY started_at DESC,CASE WHEN status IN ('failed','deferred') "
    "THEN 0 ELSE 1 END,id DESC LIMIT 1"
)


def _count(value):
    try:
        number = int(value)
        return min(max(number, 0), 1_000_000) if str(value).strip().lstrip("+-").isdigit() else 0
    except (ValueError, TypeError, OverflowError):
        return 0


def _age_hours(value, now):
    when = parse_date(value)
    return None if when is None else (now - when).total_seconds() / 3600


def _stats(value):
    if value is None:
        return {}
    try:
        if isinstance(value, str) and len(value) > 256000:
            return None
        obj = json.loads(value) if isinstance(value, str) else value
        return obj if isinstance(obj, dict) else None
    except (ValueError, TypeError):
        return None


def _check(report, code):
    severity, component, message, action = CHECKS[code]
    if any(c["code"] == code for c in report["checks"]):
        return
    report["checks"].append({
        "code": code, "severity": severity, "component": component,
        "message": message, "action": action,
    })
    if ORDER[severity] > ORDER[report["status"]]:
        report["status"] = severity


def _buffer_probe(report, cfg, now, key, organization, channel, http=None, *, db):
    """One read-only channel query, accounted in the publisher's shared ledger."""
    if not key or not organization or not channel:
        _check(report, "buffer_probe_credentials_missing")
        return
    query = (
        "query($input: ChannelInput!) { channel(input:$input) { "
        "id organizationId service timezone isQueuePaused isDisconnected isLocked } }"
    )
    try:
        client = Buffer(
            key, organization, channel, http if http is not None else HTTP(timeout=15),
            db, cfg,
        )
        result = client.query(query, {"input": {"id": channel}}, now)
        details = result.get("channel") if isinstance(result, dict) else None
        if not isinstance(details, dict) or any(
            type(details.get(flag)) is not bool
            for flag in ("isQueuePaused", "isDisconnected", "isLocked")
        ):
            _check(report, "buffer_probe_unavailable")
            return
        report["metrics"]["buffer_probe"] = "verified_readonly"
        if details.get("id") != channel or details.get("organizationId") != organization or details.get("service") != "twitter":
            _check(report, "buffer_identity_mismatch")
            return
        if details["isQueuePaused"]:
            _check(report, "buffer_channel_paused")
        if details["isDisconnected"] or details["isLocked"]:
            _check(report, "buffer_channel_disconnected")
        if details.get("timezone") != cfg["schedule"]["timezone"]:
            _check(report, "buffer_timezone_mismatch")
    except BudgetExceeded:
        _check(report, "buffer_probe_rate_limited")
    except RemoteError as error:
        if error.status in (401, 403):
            _check(report, "buffer_auth_rejected")
        elif error.status == 429:
            _check(report, "buffer_probe_rate_limited")
        else:
            _check(report, "buffer_probe_unavailable")
    except (OSError, ValueError, TypeError, KeyError):
        _check(report, "buffer_probe_unavailable")


def examine(db, cfg, now, *, enabled=True, x_sampler_enabled=True, probe_buffer=False,
            buffer_key="", buffer_org="", buffer_channel="", buffer_http=None):
    """Evaluate durable read-only evidence; never assume a scheduled post is public."""
    report = {
        "version": 1, "observed_at_utc": iso(now), "status": "ok",
        "checks": [], "metrics": {"buffer_probe": "not_run", "x_visibility": "not_verified",
                                  "checks_complete": False},
    }
    if not enabled:
        _check(report, "runtime_disabled")
    try:
        version = db.one("SELECT MAX(version) AS v FROM schema_version")
        if not version or version.get("v") != 2:
            _check(report, "schema_outdated")
            return report
        control = db.one("SELECT paused FROM control WHERE id=1")
        if control is None:
            _check(report, "database_unavailable")
            return report
        if bool(control["paused"]):
            _check(report, "operator_paused")
        worker_states = "('running','complete','deferred','failed','paused','capacity_or_budget_limited')"
        runs = db.rows(
            "SELECT id,status,started_at,finished_at,stats_json FROM runs "
            "WHERE status IN " + worker_states + WORKER_RECENCY
        )
        last = runs[0] if runs else None
        if last:
            age = _age_hours(last.get("started_at"), now)
            report["metrics"]["last_worker_at_utc"] = (
                iso(parse_date(last["started_at"])) if parse_date(last.get("started_at")) else None
            )
            state = last.get("status")
            report["metrics"]["last_worker_status"] = state
            if state == "running" and (age is None or age > 0.3):
                _check(report, "worker_stuck")
            # Starting a new run does not prove the preceding failed run recovered.
            if state == "running":
                prior = db.rows(
                    "SELECT id,status,started_at,finished_at,stats_json FROM runs "
                    "WHERE status IN ('complete','deferred','failed','paused','capacity_or_budget_limited') "
                    + WORKER_RECENCY
                )
                completed = prior[0] if prior else None
            else:
                completed = last
            if completed:
                completed_state = completed["status"]
                if completed_state in ("failed", "deferred"):
                    _check(report, "worker_failed")
                if completed_state == "capacity_or_budget_limited":
                    _check(report, "worker_capacity_limited")
                if completed_state == "paused":
                    _check(report, "operator_paused")
                details = _stats(completed.get("stats_json"))
                if details is None:
                    _check(report, "run_diagnostics_invalid")
                else:
                    stage = details.get("generation_stage")
                    if isinstance(stage, str) and stage in ALLOWED_STAGES:
                        report["metrics"]["last_generation_stage"] = stage
                    elif stage is not None:
                        _check(report, "run_diagnostics_invalid")
                    outcome = details.get("editorial_outcome")
                    if isinstance(outcome, str) and outcome in ALLOWED_OUTCOMES:
                        report["metrics"]["last_editorial_outcome"] = outcome
                    elif outcome is not None:
                        _check(report, "run_diagnostics_invalid")
                    for field in ("collected", "fresh_candidates", "x_trend_candidates",
                                  "selected_topics", "generated", "submitted"):
                        if field in details:
                            report["metrics"][field] = _count(details[field])
                    if details.get("generation_deferred") is True:
                        _check(report, "generation_deferred")
                    if details.get("ai_budget_limited") is True:
                        _check(report, "ai_budget_limited")
                    diagnostics = details.get("source_diagnostics")
                    if diagnostics is not None and not isinstance(diagnostics, list):
                        _check(report, "run_diagnostics_invalid")
                    elif diagnostics:
                        good = sum(
                            isinstance(x, dict) and x.get("status") == "read_ok"
                            for x in diagnostics
                        )
                        report["metrics"]["readable_sources"] = good
                        report["metrics"]["reported_sources"] = len(diagnostics)
                        if not good:
                            _check(report, "source_all_unavailable")
                        elif good < len(diagnostics):
                            _check(report, "source_partial_unavailable")
        elif enabled and not bool(control["paused"]):
            _check(report, "worker_missing")
        if enabled and not bool(control["paused"]) and last and (age is None or age > max(2.5, cfg["schedule"]["interval_hours"] * 1.5)):
            _check(report, "worker_overdue")

        counts = {r["status"]: _count(r["n"]) for r in db.rows(
            "SELECT status,COUNT(*) AS n FROM posts GROUP BY status"
        ) if isinstance(r.get("status"), str)}
        for field in ("ready", "queued", "published", "sending", "uncertain", "failed"):
            report["metrics"][field + "_posts"] = counts.get(field, 0)
        # A newly claimed post may legitimately be in-flight. Alarm only for
        # an explicit uncertain state or a sending request older than 15 min.
        pending = db.one(
            "SELECT COUNT(*) AS n FROM posts WHERE status='sending' "
            "AND (submitted_at IS NULL OR submitted_at<?)",
            (iso(now - timedelta(minutes=15)),),
        )
        if counts.get("uncertain", 0) or (pending and pending["n"]):
            _check(report, "delivery_uncertain")
        if counts.get("failed", 0):
            _check(report, "delivery_failed")
        queue = db.one("SELECT MIN(due_at) AS earliest FROM posts WHERE status='queued'")
        queue_age = _age_hours(queue.get("earliest"), now) if queue else None
        if queue_age is not None and queue_age > 8:
            _check(report, "queue_reconciliation_late")
        latest = db.one("SELECT MAX(submitted_at) AS last_sent FROM posts WHERE submitted_at IS NOT NULL")
        valid = db.one(
            "SELECT COUNT(*) AS n FROM posts WHERE status='ready' AND expires_at>?",
            (iso(now + timedelta(minutes=cfg["schedule"]["lead_minutes"])),),
        )
        if enabled and last and not bool(control["paused"]) and not (valid or {}).get("n") and not counts.get("queued", 0):
            last_sent = (latest or {}).get("last_sent")
            # For a never-published account, use the first completed worker as
            # the initial baseline; first-run/short gaps are not outages.
            if not last_sent:
                first = db.one("SELECT MIN(started_at) AS first_run FROM runs "
                               "WHERE status IN ('running','complete','deferred','failed','paused','capacity_or_budget_limited')")
                last_sent = (first or {}).get("first_run")
            last_sent_age = _age_hours(last_sent, now)
            if last_sent_age is not None and last_sent_age > 18:
                _check(report, "inventory_empty_18h")

        reserved = db.one(
            "SELECT COUNT(*) AS n FROM api_usage "
            "WHERE provider='openai' AND result='reserved' AND created_at<?",
            (iso(now - timedelta(minutes=15)),),
        )
        report["metrics"]["unconfirmed_ai_requests"] = _count((reserved or {}).get("n"))
        if report["metrics"]["unconfirmed_ai_requests"]:
            _check(report, "ai_reservation_unknown")

        if cfg.get("x_tracking", {}).get("enabled") is True:
            if not x_sampler_enabled:
                _check(report, "x_sampler_disabled")
            sampler = db.rows(
                "SELECT status,started_at,stats_json FROM runs WHERE status LIKE ? "
                "ORDER BY started_at DESC LIMIT 1",
                ("x_agent_reach_%",),
            )
            if not sampler:
                _check(report, "x_sampler_missing")
            else:
                record = sampler[0]
                report["metrics"]["last_x_collector_at_utc"] = iso(parse_date(record["started_at"])) if parse_date(record.get("started_at")) else None
                if record.get("status") != "x_agent_reach_complete":
                    _check(report, "x_sampler_failed")
                sample_age = _age_hours(record.get("started_at"), now)
                if sample_age is None or sample_age > max(2.5, cfg.get("x_tracking", {}).get("agent_reach", {}).get("interval_minutes", 120) / 60 * 2.5):
                    _check(report, "x_sampler_stale")
                sample_stats = _stats(record.get("stats_json"))
                snapshot = sample_stats.get("x_trends") if sample_stats else None
                if isinstance(snapshot, dict):
                    observed_age = _age_hours(snapshot.get("observed_at"), now)
                    if (snapshot.get("status") != "sampled"
                            or observed_age is None or observed_age > 3
                            or observed_age < -5 / 60):
                        _check(report, "x_snapshot_unusable")
                elif sample_stats is None:
                    _check(report, "run_diagnostics_invalid")
        if probe_buffer:
            _buffer_probe(report, cfg, now, buffer_key, buffer_org, buffer_channel,
                          buffer_http, db=db)
        report["metrics"]["checks_complete"] = True
        return report
    except Exception:
        _check(report, "database_unavailable")
        return report


def run_check(*, now=None, database_url=None, auto_probe=False, force_probe=False, db_factory=Database):
    now = now or now_utc()
    report = {"version": 1, "observed_at_utc": iso(now), "status": "ok", "checks": [],
              "metrics": {"buffer_probe": "not_run", "x_visibility": "not_verified",
                          "checks_complete": False}}
    try:
        base = load("config/settings.json")
        manifest = json.loads(Path("config/production-profile.json").read_text(encoding="utf-8"))
        cfg = build_production_config(base, manifest)
    except (ValueError, TypeError, KeyError, OSError):
        _check(report, "configuration_invalid")
        return report
    target = database_url if database_url is not None else os.environ.get("DATABASE_URL", "")
    if not target:
        _check(report, "database_url_missing")
        return report
    # Independently scheduled 24h scans. A bounded Buffer-only read is performed
    # four times per day by default, not 24 times/day. Manual opt-in checks once.
    probe = force_probe or (auto_probe and now.hour % 6 == 3)
    db = None
    try:
        db = db_factory(target)
        return examine(
            db, cfg, now,
            enabled=os.environ.get("AUTOPOST_ENABLED", "") == "true",
            x_sampler_enabled=os.environ.get("X_AGENT_REACH_ENABLED", "") == "true",
            probe_buffer=probe,
            buffer_key=os.environ.get("BUFFER_API_KEY", ""),
            buffer_org=os.environ.get("BUFFER_ORGANIZATION_ID", ""),
            buffer_channel=os.environ.get("BUFFER_CHANNEL_ID", ""),
        )
    except Exception:
        _check(report, "database_unavailable")
        return report
    finally:
        if db is not None:
            try:
                db.close()
            except Exception:
                pass


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read-only X publishing health scan")
    parser.add_argument("--report", required=True)
    parser.add_argument("--auto-buffer-probe", action="store_true")
    parser.add_argument("--probe-buffer", action="store_true")
    args = parser.parse_args(argv)
    result = run_check(auto_probe=args.auto_buffer_probe, force_probe=args.probe_buffer)
    if re.fullmatch(r"[0-9]{1,25}", os.environ.get("GITHUB_RUN_ID", "")):
        result["run_id"] = os.environ["GITHUB_RUN_ID"]
    payload = json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2)
    destination = Path(args.report)
    # The workflow supplies a private runner-temp report path; no database writes.
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(payload + "\n", encoding="utf-8")
    print(payload)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as file:
            file.write("## 发帖健康巡检\n\n状态：" + result["status"] + "\n\n")
            for issue in result["checks"]:
                file.write("- **" + issue["component"] + "** / " + issue["code"]
                           + " — " + issue["message"] + "\n")
            if not result["checks"]:
                file.write("目前可核查的链路指标未发现异常；不代表已验证 X 页面可见性。\n")
    return 1 if result["status"] == "critical" else 0


if __name__ == "__main__":
    raise SystemExit(main())
