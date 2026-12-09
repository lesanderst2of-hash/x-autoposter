"""Account-free estimates and repeatable transport simulations; no provider calls."""

import copy
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import validate
from .database import Database
from .demo import FixtureAI, FixtureBuffer, FixtureCollector
from .models import MODEL_PROFILES
from .pipeline import Pipeline
from .transport import RemoteError
from .util import UTC, digest, iso, parse_date

PROFILES = {
    "four_runs": dict(
        interval_hours=6, max_per_run=5, lookahead_hours=12, cron_utc="17 0,6,12,18 * * *"
    ),
    "six_runs": dict(
        interval_hours=4, max_per_run=4, lookahead_hours=12, cron_utc="17 0,4,8,12,16,20 * * *"
    ),
}
SCENARIOS = ("normal", "missed_run", "source_shortage", "read_outage", "ambiguous_delivery")


def profile_config(cfg, profile):
    result = copy.deepcopy(cfg)
    if profile != "current":
        result["schedule"].update(PROFILES[profile])
    validate(result)
    return result


def estimate(cfg, days=30, input_tokens=30000, output_tokens=4000, run_minutes=3):
    s, a = cfg["schedule"], cfg["ai"]
    runs_per_day = 24 / s["interval_hours"]
    runs = runs_per_day * days
    generation_capacity = runs_per_day * s["max_per_run"]
    random_daily = s.get("mode", "fixed") == "random_daily"
    slot_capacity = s["daily_target"] if random_daily else len(s["slots"])
    feasible_target = min(s["daily_target"], generation_capacity, slot_capacity)
    cost_per_run = (
        input_tokens * a["input_usd_per_million"] + output_tokens * a["output_usd_per_million"]
    ) / 1_000_000
    rates = MODEL_PROFILES[a["model"]]
    cache_write_upper = (
        runs
        * (
            input_tokens * max(rates["input_usd_per_million"], rates["cache_write_usd_per_million"])
            + output_tokens * rates["output_usd_per_million"]
        )
        / 1_000_000
    )
    warnings = []
    if generation_capacity < s["daily_target"]:
        warnings.append("任务容量低于每日目标；即使素材充分也无法必达")
    if slot_capacity < s["daily_target"]:
        warnings.append("每日发布时间槽少于目标")
    budget_enabled = a.get("budget_limits_enabled", True)
    if budget_enabled and runs * cost_per_run > a["monthly_budget_usd"]:
        warnings.append("按给定 token 假设会触及预算；系统将少生成")
    if s.get("lookahead_hours", s["interval_hours"]) <= s["interval_hours"]:
        warnings.append("队列覆盖约一个调度周期；漏跑会出现空窗")
        if random_daily:
            warnings.append("随机时刻可能落在任务启动后的提前量空窗；应增加队列覆盖时间")
    return {
        "account_connections": 0,
        "network_calls": 0,
        "billable_calls": 0,
        "assumptions": {
            "days": days,
            "input_tokens_per_active_run": input_tokens,
            "output_tokens_per_active_run": output_tokens,
            "minutes_per_run": run_minutes,
            "buffer_reads_per_run": "4–5; 单页查询，不含人工操作/重试/额外分页",
            "model": a["model"],
            "token_prices_from_config": True,
            "output_tokens_include_reasoning": True,
            "ordinary_input_no_cache_savings": True,
            "service_tier": "default; Standard/global, short context",
            "default_cache_mode": a.get("prompt_cache_mode", "automatic on legacy model"),
        },
        "runs_per_day": runs_per_day,
        "maximum_posts_per_run": s["max_per_run"],
        "daily_target": s["daily_target"],
        "schedule_mode": s.get("mode", "fixed"),
        "daily_slot_capacity": slot_capacity,
        "nominal_generation_capacity": generation_capacity,
        "one_missed_run_capacity": max(0, runs_per_day - 1) * s["max_per_run"],
        "ai_cost_estimate_usd": round(runs * cost_per_run, 4),
        "ai_cache_write_upper_estimate_usd": round(cache_write_upper, 4),
        "ai_budget_limits_enabled": budget_enabled,
        "ai_monthly_cap_usd": a["monthly_budget_usd"] if budget_enabled else None,
        "actions_estimated_minutes": int(runs * run_minutes),
        "actions_timeout_bound_minutes": int(runs * 8),
        "buffer_estimated_requests": [
            int(runs * 4 + days * feasible_target),
            int(runs * 5 + days * feasible_target),
        ],
        "buffer_rolling_30_day_local_budget": cfg["buffer"]["monthly_request_budget"],
        "publication_guarantee": False,
        "warnings": warnings,
        "limitations": "这是参数估算，未调用真实模型；合格率、token、免费额度及可用性需上线后测量。Actions分钟不含CI/其他仓库；费用预算按UTC自然月，Buffer按滚动30天。",
    }


class NoNetwork:
    offline = True

    def json(self, *args, **kwargs):
        raise AssertionError("Simulation attempted network")

    def request(self, *args, **kwargs):
        raise AssertionError("Simulation attempted network")


def task_times(start, end, cron):
    minute, hour, day, month, weekday = cron.split()
    if (day, month, weekday) != ("*", "*", "*"):
        raise ValueError("Offline simulation supports daily UTC cron schedules only")

    def expand(field, maximum):
        values = set()
        for item in field.split(","):
            base, sep, step = item.partition("/")
            step = int(step) if sep else 1
            if base == "*":
                low, high = 0, maximum
            elif "-" in base:
                low, high = map(int, base.split("-"))
            else:
                low = high = int(base)
            if step < 1 or not 0 <= low <= high <= maximum:
                raise ValueError("Invalid UTC cron range/step")
            values.update(range(low, high + 1, step))
        return sorted(values)

    result = []
    date = start.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    while date < end:
        for h in expand(hour, 23):
            for m in expand(minute, 59):
                tick = date.replace(hour=h, minute=m)
                if start <= tick < end:
                    result.append(tick)
        date += timedelta(days=1)
    return sorted(result)


def seed_transport_fixture(db, now, index, expires_hours):
    """Pre-approved synthetic outbox, explicitly NOT proof of AI editorial quality."""
    identity = "transport-fixture-" + str(index)
    text = "[SIMULATION ONLY] Synthetic outbox record " + str(index)
    db.add_post(
        dict(
            id=digest(identity),
            topic_id=digest("topic:" + identity),
            topic_label=identity,
            text=text,
            text_hash=digest(text),
            evidence_json='{"synthetic":true}',
            quality_score=90,
            value_score=90,
            generated_at=iso(now),
            expires_at=iso(now + timedelta(hours=expires_hours)),
            status="ready",
            run_id="offline-simulation",
            updated_at=iso(now),
            news_ids=[],
        ),
        now,
    )


def simulate(cfg, days=7, scenario="normal"):
    if not 1 <= days <= 30 or scenario not in SCENARIOS:
        raise ValueError("Simulation days must be 1..30 and scenario must be supported")
    tz = ZoneInfo(cfg["schedule"]["timezone"])
    start_local = datetime(2026, 10, 12, tzinfo=tz)
    start = start_local.astimezone(UTC)
    # Warm up one preceding day; derive exact UTC ticks from the configured cron.
    end = start + timedelta(days=days)
    buffer = FixtureBuffer()
    original_snapshot = buffer.snapshot

    def snapshot(current, since):
        result = original_snapshot(current, since)
        result["channel"]["timezone"] = cfg["schedule"]["timezone"]
        if scenario == "read_outage" and current >= start and fault_tick:
            raise RemoteError("synthetic read outage", 503)
        return result

    buffer.snapshot = snapshot
    runs, peak, seed_index = [], 0, 0
    with tempfile.TemporaryDirectory(prefix="xautoposter-sim-") as temp:
        db = Database("sqlite:///" + str(Path(temp) / "simulation.db"))
        try:
            # This disposable database holds only synthetic simulation fixtures.
            # Avoid disk syncs and rollback-file churn on Windows; real databases
            # and cost ledgers keep Database's durability defaults. Initialize inside the
            # cleanup scope so a schema failure also closes SQLite before removal.
            db.execute("PRAGMA journal_mode=MEMORY")
            db.execute("PRAGMA synchronous=OFF")
            db.initialize()
            db.set_paused(False, "offline transport simulation", start)
            collector, ai = FixtureCollector(count=0), FixtureAI()
            pipeline = Pipeline(cfg, db, collector, ai, buffer, NoNetwork())
            day_runs = {}
            for now in task_times(start - timedelta(days=1), end, cfg["schedule"]["cron_utc"]):
                warmup = now < start
                day_key = str(now.astimezone(tz).date())
                fault_tick = day_runs.get(day_key, 0) == 1
                day_runs[day_key] = day_runs.get(day_key, 0) + 1
                if scenario == "missed_run" and not warmup and fault_tick:
                    runs.append({"time": iso(now), "status": "synthetic_task_missed"})
                    continue
                ready = db.posts(["ready"])
                available = (
                    2
                    if scenario == "source_shortage" and not warmup
                    else cfg["schedule"]["max_per_run"]
                )
                for _ in range(max(0, available - len(ready))):
                    seed_transport_fixture(db, now, seed_index, cfg["collection"]["max_age_hours"])
                    seed_index += 1
                if scenario == "ambiguous_delivery" and not warmup and fault_tick:
                    buffer.mode = "timeout_accepted"
                else:
                    buffer.mode = "ok"
                result = pipeline.run(now)
                if not warmup:
                    runs.append({"time": iso(now), **result})
                peak = max(peak, len([p for p in buffer.remote if p["status"] == "scheduled"]))
            # Final read-only fixture reconciliation; cannot generate/submit.
            db.set_paused(True, "simulation ended", end)
            pipeline.run(end)
            by_day = {str((start_local + timedelta(days=i)).date()): 0 for i in range(days)}
            for p in buffer.remote:
                sent = parse_date(p.get("sentAt"))
                if sent:
                    day = str(sent.astimezone(tz).date())
                    if day in by_day:
                        by_day[day] += 1
            uncertain_count = len(db.posts(["uncertain"]))
            ids = [p["text"] for p in buffer.remote]
            return {
                "scenario": scenario,
                "days": days,
                "timezone": str(tz),
                "scope": "排队/调度/故障恢复演练；使用预先合格的虚构outbox，未模拟真实模型判断与新闻质量",
                "network_calls": 0,
                "billable_calls": 0,
                "real_posts": 0,
                "published_per_day": by_day,
                "simulated_published": sum(by_day.values()),
                "peak_queue": peak,
                "queue_capacity": cfg["buffer"]["queue_capacity"],
                "simulated_create_attempts_including_warmup": buffer.create_calls,
                "duplicate_remote_texts": len(ids) - len(set(ids)),
                "unresolved_delivery_records": uncertain_count,
                "paused_runs": sum(r.get("status") == "paused" for r in runs),
                "expired_ready": len(db.posts(["expired"])),
                "safety_check": peak <= cfg["buffer"]["queue_capacity"]
                and len(ids) == len(set(ids)),
                "runs": runs,
            }
        finally:
            db.close()
