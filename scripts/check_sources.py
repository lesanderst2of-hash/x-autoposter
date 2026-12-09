"""Keyless public RSS preflight; no .env, AI, Buffer, database or paid calls."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from xautoposter.collectors import Collector  # noqa: E402
from xautoposter.config import load  # noqa: E402
from xautoposter.security import atomic_write  # noqa: E402
from xautoposter.transport import HTTP  # noqa: E402
from xautoposter.util import iso, now_utc  # noqa: E402

import json  # noqa: E402


def check(cfg, http, now, progress=None):
    result = {"checked_at_utc": iso(now), "ai_calls": 0, "buffer_calls": 0, "credentials_read": False, "source_checks": []}
    for src in cfg["sources"]:
        if not src.get("enabled"):
            continue
        row = {"source": src["id"], "eligible_recent_items": 0}
        if progress:
            progress("正在读取 " + src["id"] + "…")
        # Do not load any SOURCE_* credentials, even inherited environment values.
        if src["kind"] != "rss" or src.get("token_env"):
            row["status"] = "skipped_authenticated_or_non_rss_source"
        else:
            only = {**cfg, "sources": [src]}
            collector = Collector(http, only)
            items = collector.collect(now)
            row["eligible_recent_items"] = len(items)
            row["status"] = "unavailable" if collector.errors else "read_ok"
            if collector.errors:
                row["error_type"] = collector.errors[0]["error_type"]
        result["source_checks"].append(row)
    result["note"] = "read_ok 仅表示当前 RSS 可读取；近期合格条数可能为零，不证明 X 热度或达到每日目标。没有运行 AI 或发送帖子。"
    return result


def main():
    print("检查公开 RSS：不读取密钥，不调用 AI，不发布…", flush=True)
    cfg = load(ROOT / "config/settings.json")
    result = check(cfg, HTTP(timeout=12), now_utc(), progress=lambda message: print(message, flush=True))
    atomic_write(ROOT / "reports/source-check.json", json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    for row in result["source_checks"]:
        print(f"{row['source']}: {row['status']}，近期候选 {row['eligible_recent_items']} 条", flush=True)
    print(result["note"], flush=True)
    return 0 if all(row["status"] == "read_ok" for row in result["source_checks"]) else 2


if __name__ == "__main__":
    raise SystemExit(main())
