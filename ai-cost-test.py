#!/usr/bin/env python3
"""Optional, bounded three-stage cost benchmark for an existing x-autoposter project.

Default is offline. --paid explicitly uses the locally saved OpenAI key.
No source fetching, Buffer/X, production DB, configuration writes, or key output.
"""

import argparse
import copy
import json
import math
import os
from pathlib import Path

from xautoposter.ai import BudgetExceeded, ContentResponseError, OpenAI
from xautoposter.ai_connection import CredentialsError, apply_failure, read_key, verify_model
from xautoposter.config import load
from xautoposter.cost_testing import LimitedLedger, MeteredHTTP
from xautoposter.database import Database
from xautoposter.demo import news_fixtures
from xautoposter.local_proxy import openai_http, route_info
from xautoposter.models import MODEL_PROFILES
from xautoposter.quality import draft_check, eligible_clusters, review_passes
from xautoposter.security import atomic_write, local_file_lock
from xautoposter.transport import RemoteError
from xautoposter.util import digest, iso, now_utc

ROOT = Path(__file__).resolve().parent
DAILY_CAP = 0.10
MONTHLY_CAP = 0.30
RUN_CAP = 0.10
STAGES = ("rank", "compose", "audit")
SCENARIO_INSTRUCTION = """This is a CLOSED FICTIONAL BENCHMARK, not factual public news.
The supplied fictional events are premises for this scenario only. Judge evidence support within
the scenario. Reliability means support by its configured fictional primary sources, not real-world
verification. Never present these events as real. Start each draft body with [模拟]. Do not invent
any further scenario facts. The normal quality, safety, evidence and duplication checks still apply.
"""


def ensure_model(cfg):
    if cfg["ai"]["model"] != "gpt-6.1-sol":
        raise ValueError("本次工具仅核实了 gpt-6.1-sol；不会自动更换模型。")


def offline_estimate(cfg, days=30, targets=(15, 20)):
    ensure_model(cfg)
    budget_limits_enabled = cfg["ai"].get("budget_limits_enabled", True) is not False
    rates = MODEL_PROFILES[cfg["ai"]["model"]]
    runs = 24 / cfg["schedule"]["interval_hours"]
    per_run = cfg["schedule"]["max_per_run"]
    cases = []
    for name, inputs, outputs in (("精简假设", 10000, 2000),
                                  ("常规假设", 30000, 4000),
                                  ("较长素材假设", 60000, 6000)):
        ordinary_cost = (inputs * rates["input_usd_per_million"]
                         + outputs * rates["output_usd_per_million"]) / 1_000_000
        write_upper = (inputs * rates["cache_write_usd_per_million"]
                       + outputs * rates["output_usd_per_million"]) / 1_000_000
        projections = []
        for target in targets:
            needed = math.ceil(target / per_run)
            projections.append({
                "daily_target": target, "monthly_target_posts": target * days,
                "minimum_active_full_batches_per_day": needed,
                "schedule_capacity_sufficient": target <= runs * per_run,
                "ordinary_input_monthly_usd_optimized": round(needed * days * ordinary_cost, 4),
                "ordinary_input_monthly_usd_all_runs_active": round(runs * days * ordinary_cost, 4),
                "all_input_cache_write_monthly_upper_usd": round(runs * days * write_upper, 4),
            })
        cases.append({"name": name, "input_tokens_total_per_batch": inputs,
                      "output_tokens_total_per_batch_including_reasoning": outputs,
                      "usd_per_full_batch_ordinary_input": round(ordinary_cost, 6),
                      "projections": projections})
    return {
        "status": "offline_assumptions_only", "real_api_calls": 0,
        "model": cfg["ai"]["model"], "prices_verified_date": "2026-10-11",
        "price_source": "https://developers.openai.com/api/docs/models/gpt-6.1-sol",
        "rates_usd_per_million": rates, "service_tier": "default (Standard/global)",
        "days": days, "scheduled_runs_per_day": runs, "max_posts_per_batch": per_run,
        "ai_calls_per_complete_batch": 3, "cases": cases,
        "budget_limits_enabled": budget_limits_enabled,
        "existing_production_monthly_cap_usd": cfg["ai"]["monthly_budget_usd"] if budget_limits_enabled else None,
        "batch_cost_needed_for_all_runs_within_existing_cap_usd":
            round(cfg["ai"]["monthly_budget_usd"] / (runs * days), 6) if budget_limits_enabled else None,
        "limitations": [
            "These are token assumptions, not measurements or guaranteed monthly bills.",
            "Each complete batch includes rank, compose and audit; output includes reasoning once.",
            "Optimized minimum assumes every full batch qualifies and remaining runs skip AI.",
            "Four scheduled runs do not require four paid batches when the daily target is met.",
            ("Low quality, insufficient sources or configured budget means fewer posts."
             if budget_limits_enabled else "Project AI amount caps are disabled; usage and charges are still recorded."),
            "No cache savings, tools, images, paid sources, tax or currency conversion assumed.",
        ],
    }


class BenchmarkAI(OpenAI):
    def call(self, stage, instruction, data, schema, now):
        self.http.stage = stage
        return super().call(stage, SCENARIO_INSTRUCTION + instruction, data, schema, now)


def measured_projection(cfg, records, qualified, days, targets, cost, complete):
    runs = 24 / cfg["schedule"]["interval_hours"]
    budget_limits_enabled = cfg["ai"].get("budget_limits_enabled", True) is not False
    usable = complete and qualified > 0 and len(records) == 3 and all(
        r.get("billing_status") in ("charged", "charged_upper_bound") for r in records
    )
    result = {"usable_for_rough_projection": usable, "sample_batches": 1,
              "days": days, "scheduled_runs_per_day": runs,
              "sample_cost_or_upper_bound_usd": round(cost, 8),
              "sample_qualified_posts": qualified,
              "warnings": ["One synthetic batch is not representative of your future editorial requirements.",
                           "Actual source length, history, pass rate and reasoning can change monthly cost."]}
    if not usable:
        result["warnings"].append("Incomplete/zero-qualified test: no per-post or full-month estimate.")
        return result
    if not all(r["standard_tier_confirmed"] for r in records):
        result["warnings"].append("Response did not confirm Standard tier for every stage; reconcile Platform billing.")
    result.update(
        billing_is_upper_bound=any(r["billing_status"] == "charged_upper_bound" for r in records),
        input_tokens_per_batch=sum(r["input_tokens"] for r in records),
        output_tokens_per_batch_including_reasoning=sum(r["output_tokens"] for r in records),
        monthly_cost_all_runs_active_usd=round(cost * runs * days, 4),
        planning_allowance_25_percent_usd=round(cost * runs * days * 1.25, 4),
        budget_limits_enabled=budget_limits_enabled,
        exceeds_existing_monthly_cap=(cost * runs * days > cfg["ai"]["monthly_budget_usd"]
                                     if budget_limits_enabled else None),
        expected_daily_qualified_at_sample_yield=runs * qualified,
        targets=[{"daily_posts": target, "monthly_posts": target * days,
                  "same_yield_minimum_batches_per_day": math.ceil(target / qualified),
                  "same_yield_schedule_capacity_sufficient": target <= runs * qualified,
                  "cost_if_sample_repeats_with_needed_full_batches_usd":
                      round(math.ceil(target / qualified) * days * cost, 4)} for target in targets],
    )
    return result


def scenario_data(now):
    news = news_fixtures(now, count=8)
    for original in news[:4]:
        duplicate = copy.deepcopy(original)
        duplicate.update(url=original["url"] + "-syndicated", primary_source=0,
                         publisher="Synthetic secondary publisher", title="Reprint: " + original["title"])
        duplicate["id"] = digest(duplicate["url"])
        news.append(duplicate)
    recent = [{"topic_id": digest("previous-scenario-" + str(i)),
               "text": "[SIMULATION HISTORY] Previously discussed a different fictional event " + str(i)}
              for i in range(24)]
    return news, recent


def run_paid(cfg, root, *, http=None, clock=now_utc, days=30, targets=(15, 20), progress=None):
    ensure_model(cfg)
    root = Path(root)
    budget_limits_enabled = cfg["ai"].get("budget_limits_enabled", True) is not False
    result = {"status": "not_started", "model": cfg["ai"]["model"],
              "synthetic_material_only": True, "source_network_requests": 0,
              "public_posts_created": 0, "buffer_accessed": False,
              "production_database_accessed": False, "config_changed": False,
              "credentials_written": False, "maximum_billable_calls": 3,
              "budget_limits_enabled": budget_limits_enabled,
              "daily_test_cap_usd": min(DAILY_CAP, cfg["ai"]["daily_budget_usd"]) if budget_limits_enabled else None,
              "monthly_test_cap_usd": min(MONTHLY_CAP, cfg["ai"]["monthly_budget_usd"]) if budget_limits_enabled else None,
              "single_test_cap_usd": RUN_CAP if budget_limits_enabled else None,
              "stages": [], "qualified_posts": 0}
    db, metered, issued = None, None, set()
    stage, now = "local_ledger", clock()
    try:
        directory = root / "reports"
        if directory.is_symlink():
            raise ValueError("Refusing linked reports directory")
        directory.mkdir(exist_ok=True)
        ledger = directory / "ai-cost-tests.db"
        if ledger.is_symlink():
            raise ValueError("Refusing linked cost ledger")
        with local_file_lock(directory / "ai-cost-tests.lock") as acquired:
            if not acquired:
                raise BudgetExceeded()
            if not ledger.exists():
                atomic_write(ledger, "")
            if os.name != "nt" and ledger.stat().st_mode & 0o077:
                raise ValueError("Cost ledger permissions too broad")
            db = Database("sqlite:///" + str(ledger), initialize=True)
            pending = db.rows("SELECT id FROM api_usage WHERE provider='openai' AND result='reserved'")
            if pending:
                result.update(status="unresolved_previous_test",
                              prior_unresolved_request_count=len(pending),
                              message="先核对之前未确认请求的Platform用量；不会再次付费请求，不要删账本后重试。")
                return result
            stage = "credential_read"
            key, _ = read_key(root / ".env")
            stage = "network_settings"
            transport = http if http is not None else openai_http(timeout=120)
            result["route"] = route_info(transport)
            metered = MeteredHTTP(transport, cfg["ai"]["model"])
            stage = "model_verification"
            verify_model(key, cfg, metered)
            result["authentication_verified"] = True
            test_cfg = copy.deepcopy(cfg)
            if budget_limits_enabled:
                test_cfg["ai"]["daily_budget_usd"] = result["daily_test_cap_usd"]
                test_cfg["ai"]["monthly_budget_usd"] = result["monthly_test_cap_usd"]
            test_cfg["editorial"].update(
                topics=["Closed fictional scenario: datasets, open tools and reproducibility"],
                audience="Benchmark only; general readers", persona="Clearly label simulation; explain one modest implication.",
                positioning="Synthetic benchmark only, not a real account topic.",
                content_lines=["Fictional datasets, open tools and reproducibility"],
                style=["Explicit simulation label, natural phrasing and grounded analysis"])
            client = BenchmarkAI(key, metered, LimitedLedger(db, now, issued,
                                 budget_limits_enabled=budget_limits_enabled), test_cfg, clock=clock)
            news, recent = scenario_data(now)
            result.update(input_news_items=len(news), recent_history_items=len(recent),
                          temporary_editorial_configuration=True, language=test_cfg["editorial"]["language"])
            stage = "rank"
            if progress:
                progress("筛选模拟素材：一次付费请求，不重试…")
            ranked = client.rank(news, recent, now)
            selected = eligible_clusters(ranked, news, test_cfg, recent)[:cfg["schedule"]["max_per_run"]]
            result["selected_topics"] = len(selected)
            if not selected:
                result.update(status="no_selected_topics", message="没有合格选题，已停止；不凑数、不追加调用。")
                return result
            stage = "compose"
            if progress:
                progress("撰写最多五条模拟草稿：一次付费请求，不重试…")
            drafts = client.compose(selected, now)
            index = {c["key"]: c for c in selected}
            valid, seen = [], set()
            for draft in drafts:
                if draft["key"] in seen or draft["key"] not in index:
                    continue
                seen.add(draft["key"])
                checked, _ = draft_check(draft, index[draft["key"]], test_cfg,
                                         recent + [{"text": v["text"]} for v in valid])
                if checked:
                    valid.append(checked)
            result.update(generated_drafts=len(drafts), locally_valid_drafts=len(valid))
            if not valid:
                result.update(status="no_valid_drafts", message="本地事实/长度/去重检查全部拒绝，已停止。")
                return result
            stage = "audit"
            if progress:
                progress("独立审核模拟草稿：一次付费请求，不重试…")
            reviews = client.audit(valid, recent, now)
            indexed = {}
            for review in reviews:
                indexed[review["key"]] = None if review["key"] in indexed else review
            result["qualified_posts"] = sum(review_passes(indexed.get(d["key"]), test_cfg) for d in valid)
            result.update(status="completed", message="三阶段测试完成；只统计计费，不发布或保存草稿正文。")
    except (RemoteError, CredentialsError, OSError, ValueError) as error:
        apply_failure(result, error, stage, "test_failed")
    except BudgetExceeded:
        result.update(status="budget_or_lock_blocked", failure_stage=stage,
                      message="测试预算、冷却或任务锁限制；停止调用，不自动加预算或重试。")
    except ContentResponseError:
        result.update(status="response_unconfirmed", failure_stage=stage,
                      message="响应不完整、结构或usage异常；可能已计费，不自动重试。")
    finally:
        if metered:
            result["stages"] = metered.records
        rows = []
        if db:
            rows = [r for r in db.rows("SELECT id,stage,effective_usd,result FROM api_usage WHERE provider='openai'")
                    if r["id"] in issued]
            db.close()
        cost = sum(r["effective_usd"] for r in rows)
        result.update(billable_requests_attempted=len(rows),
                      cost_or_reserved_upper_bound_usd=round(cost, 8),
                      unresolved_request_count=sum(r["result"] == "reserved" for r in rows))
        result["projection"] = measured_projection(
            cfg, result["stages"], result["qualified_posts"], days, targets, cost,
            result["status"] == "completed")
        result["finished_at_utc"] = iso(clock())
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description="三阶段计费测试：默认离线估算，--paid 才使用本地密钥。")
    parser.add_argument("--paid", action="store_true", help="最多三次付费调用；金额限制遵循项目预算开关，费用保留在测试账本")
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--daily-posts", type=int, nargs="+", default=[15, 20])
    args = parser.parse_args(argv)
    if not 1 <= args.days <= 31 or any(not 1 <= n <= 100 for n in args.daily_posts):
        parser.error("days需要1..31，daily-posts需要1..100")
    os.chdir(ROOT)
    try:
        cfg = load(ROOT / "config/settings.json")
        if args.paid:
            print("使用本机已保存密钥进行最多三阶段付费测试；不访问Buffer/X，不发布帖子。", flush=True)
            result = run_paid(cfg, ROOT, days=args.days, targets=args.daily_posts,
                              progress=lambda message: print(message, flush=True))
            filename = "ai-cost-test.json"
        else:
            result = offline_estimate(cfg, args.days, args.daily_posts)
            filename = "ai-cost-estimate.json"
        print(json.dumps(result, indent=2, ensure_ascii=False))
        atomic_write(ROOT / "reports" / filename, json.dumps(result, indent=2, ensure_ascii=False) + "\n")
        print("无密钥费用报告：reports/" + filename)
        return 0 if result["status"] in ("completed", "offline_assumptions_only") else 1
    except (ValueError, OSError):
        print("无法读取项目配置或保存报告；请将本脚本放在原项目根目录，保留完整项目和reports账本。")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
