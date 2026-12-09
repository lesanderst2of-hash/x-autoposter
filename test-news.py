#!/usr/bin/env python3
"""Explicit, bounded real-news test; default is read-only and has no AI spending."""

import argparse
from pathlib import Path

from xautoposter.config import load
from xautoposter.news_live import run, save_report

ROOT = Path(__file__).resolve().parent


def main(argv=None):
    parser = argparse.ArgumentParser(description="一条真实新闻联调，生产自动发布仍关闭")
    parser.add_argument("--paid", action="store_true", help="最多3次AI请求；金额额度遵循项目配置")
    parser.add_argument("--publish-one", action="store_true", help="仅允许一条独立审核通过的新闻进入Buffer")
    args = parser.parse_args(argv)
    try:
        cfg = load(ROOT / "config/settings.json")
        limits = "项目未设置AI金额上限，费用继续记录" if cfg["ai"].get("budget_limits_enabled", True) is False else "保留原AI测试金额上限"
        print(limits + "；保留原测试账本，不启动全天发布。", flush=True)
        result = run(cfg, ROOT, paid=args.paid, publish=args.publish_one,
                     progress=lambda text: print(text, flush=True))
        save_report(ROOT, result)
        print("状态：" + result["status"] + "\n" + result.get("message", ""), flush=True)
        if result.get("error_code"):
            print("原因：" + result["error_code"], flush=True)
        if result.get("preview"):
            print("新闻阶段：" + result["preview"]["status"] + "；合格数量：" + str(result["preview"]["qualified_posts"]), flush=True)
            print(result["preview"].get("message", ""), flush=True)
        print("本次AI计费/预留：$" + str(result["ai_cost_or_reserved_upper_bound_usd"]), flush=True)
        print("报告：原项目 reports/news-live-test.json；正文和状态见news-live-test.txt。", flush=True)
        return 0 if result["status"] in ("scheduled", "sending", "sent", "preflight_only", "approved_preview_only") else 1
    except KeyboardInterrupt:
        print("已中断。请求可能已接收或计费；保留全部reports账本，重复执行先核对，不删除记录重试。", flush=True)
    except (OSError, ValueError):
        print("配置或报告保存失败。保留项目和账本，先核对原报告、Buffer与X。", flush=True)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
