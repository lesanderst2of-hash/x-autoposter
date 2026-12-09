"""Offline launcher, usable from any working directory and paths containing spaces."""

import os
import sys
from pathlib import Path

if sys.version_info < (3, 11):
    print("需要 Python 3.11 或以上。安装后重新打开启动脚本；没有读取任何密钥。")
    raise SystemExit(2)

ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))

from xautoposter.cli import main  # noqa: E402
from xautoposter.doctor import diagnose  # noqa: E402

if __name__ == "__main__":
    result = diagnose()
    labels = {"passed": "通过", "pending": "待配置", "failed": "需修复"}
    for item in result["checks"]:
        print("[" + labels[item["state"]] + "] " + item["message"], flush=True)
    if not result["offline_ready"]:
        print("离线环境自检未通过，请按报告中的提示修复后再启动。")
        raise SystemExit(2)
    raise SystemExit(main(["ui", "--auto-port", "--open-browser"]))
