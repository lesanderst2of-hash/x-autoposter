#!/usr/bin/env python3
"""Add vetted stock RSS feeds offline; never read .env or access provider APIs."""

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from xautoposter.security import atomic_write  # noqa: E402
from xautoposter.source_expansion import expand  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description="补充公开官方RSS，保留已有源开关/预算/密钥/账本。")
    parser.add_argument("--project", type=Path, default=ROOT)
    parser.add_argument("--check", action="store_true", help="仅检查，不修改配置")
    args = parser.parse_args(argv)
    try:
        result = expand(args.project, check_only=args.check)
        if not args.check:
            atomic_write(
                args.project / "reports/source-expansion.json",
                json.dumps(result, ensure_ascii=False, indent=2) + "\n",
            )
    except (OSError, ValueError, KeyError, TypeError):
        print(
            "未完成信息源扩充。请关闭旧控制台，核对完整项目和配置；没有调用AI或Buffer。", flush=True
        )
        return 2
    print("状态：" + result["status"], flush=True)
    print("新增来源：" + ("、".join(result["added_sources"]) or "无，保留原有源设置"), flush=True)
    print(
        ("扩充后预计启用来源数：" if args.check else "启用来源数：")
        + str(result["enabled_sources_after"])
        + "；实际采集可用性与新鲜素材需RSS报告核对。",
        flush=True,
    )
    print(
        str(result["max_age_hours"]) + "小时时效规则与预算保持，费用$0。",
        flush=True,
    )
    if result["configuration_changed"]:
        print("已备份原配置：config/before-source-expansion.json。", flush=True)
    elif args.check:
        print("仅检查，没有修改配置或创建配置备份。", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
