"""Run local onboarding or a bounded real X connectivity test. No secret argv."""

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from xautoposter.buffer_connection import connect, save_report, smoke  # noqa: E402
from xautoposter.config import load  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description="Buffer→X连接与单帖测试；不启用全天自动化。")
    parser.add_argument("--test", action="store_true", help="检查已有测试帖，否则只读检查")
    parser.add_argument("--publish-one", action="store_true", help="授权最多1条固定测试帖，约2分钟后发布")
    args = parser.parse_args(argv)
    if args.publish_one and not args.test:
        parser.error("--publish-one requires --test")
    print("只连接Buffer官方API；不调用OpenAI、不更改AI预算、不启动云端任务。", flush=True)
    if args.publish_one:
        print("本次允许公开发布一条测试帖；同一频道重复运行只查询已有帖子。", flush=True)
    try:
        cfg = load(ROOT / "config/settings.json")
        result = smoke(cfg, ROOT, publish=args.publish_one, progress=lambda text: print(text, flush=True)) if args.test else connect(cfg, ROOT)
        name = "x-live-test" if args.test else "buffer-connection"
        save_report(ROOT, result, name)
        print("状态：" + result["status"] + "\n" + result.get("message", ""), flush=True)
        if result.get("channel"):
            print("目标X账号：@" + result["channel"]["name"], flush=True)
        if result.get("buffer_post_id"):
            print("Buffer帖子ID：" + result["buffer_post_id"], flush=True)
        print("报告：原项目 reports/" + name + ".json（不含密钥）", flush=True)
        return 0 if result["status"] in ("connected_readonly", "ready_readonly", "scheduled", "sending", "sent") else 1
    except KeyboardInterrupt:
        print("已中断。发布请求可能已接收，保留reports账本；再次运行只核对，不直接重发。", flush=True)
    except (OSError, ValueError):
        print("配置或报告保存失败。保留项目和reports，先核对Buffer/X；不要重复创建帖子。", flush=True)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
