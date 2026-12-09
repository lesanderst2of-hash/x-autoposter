#!/usr/bin/env python3
"""Real RSS/JSON preview with shared metering and the project budget switch."""

import argparse
from pathlib import Path

from xautoposter.config import load
from xautoposter.news_preview import DAILY_CAP, MONTHLY_CAP, RUN_CAP, run_preview, save_report

ROOT = Path(__file__).resolve().parent


def main(argv=None):
    parser = argparse.ArgumentParser(description="真实公开 RSS 内容预览；默认只收集，--paid 才调用 AI。")
    parser.add_argument("--paid", action="store_true", help="最多三次付费请求、一条预览，不发布；共用原测试账本")
    parser.add_argument("--restart-confirmed-legacy", action="store_true", help="只重测已确认且未保存草稿的v1.0预算中止；保留旧费用")
    args = parser.parse_args(argv)
    try:
        cfg = load(ROOT / "config/settings.json")
        if args.paid:
            if cfg["ai"].get("budget_limits_enabled", True) is not False:
                daily = min(DAILY_CAP, cfg["ai"]["daily_budget_usd"])
                monthly = min(MONTHLY_CAP, cfg["ai"]["monthly_budget_usd"])
                print(f"使用本机已有 OpenAI 密钥：单次 ${RUN_CAP}、每日共享 ${daily}、每月共享 ${monthly}。", flush=True)
            else:
                print("使用本机已有 OpenAI 密钥：项目未设置 AI 金额上限，所有费用继续写入共享测试账本。", flush=True)
            print("最多三次付费请求；素材或选题不合格、冷却、任务锁、请求不确定都会停止。请保留 reports 账本。", flush=True)
        result = run_preview(cfg, ROOT, paid=args.paid, restart_confirmed_legacy=args.restart_confirmed_legacy,
                             progress=lambda text: print(text, flush=True))
        save_report(ROOT, result)
        print(result.get("message", result["status"]), flush=True)
        print("合格预览：" + str(result["qualified_posts"]) + "；本次计费或预留上界：$"
              + str(result["cost_or_reserved_upper_bound_usd"]), flush=True)
        print("报告：reports/news-preview.json；可直接打开 reports/news-preview.txt 看正文。", flush=True)
        return 0 if result["status"] in ("completed", "collection_only", "no_recent_news", "already_previewed",
                                        "no_selected_topics", "no_valid_drafts") else 1
    except KeyboardInterrupt:
        print("已中断。请求可能已计费；保留 reports 账本，先核对用量，不要连续重试。", flush=True)
        return 1
    except (OSError, ValueError):
        print("配置或报告保存失败。请保留项目和 reports；没有连接发布账号。", flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
