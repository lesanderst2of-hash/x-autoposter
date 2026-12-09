"""Local setup checks only. Never load .env, inspect keys, resolve DNS or call APIs."""

import importlib.util
import platform
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .config import load


def diagnose(config="config/settings.json"):
    checks = []

    def add(name, state, message, required=True):
        checks.append({"name": name, "state": state, "message": message, "required": required})

    add(
        "python",
        "passed" if sys.version_info >= (3, 11) else "failed",
        "Python " + platform.python_version() + "；要求 3.11 或以上。",
    )
    cfg = None
    path = Path(config)
    try:
        cfg = load(path)
        add("configuration", "passed", "本地配置格式与参数校验通过。")
    except ZoneInfoNotFoundError:
        add("configuration", "failed", "时区不可用：核对时区名称并安装 requirements.txt。")
    except Exception:
        add("configuration", "failed", "配置无法读取或校验失败：检查 config/settings.json。")
    try:
        ZoneInfo("Asia/Shanghai")
        add("timezone", "passed", "IANA 时区数据可用。")
    except ZoneInfoNotFoundError:
        add("timezone", "failed", "缺少时区数据：运行 python -m pip install -r requirements.txt。")
    try:
        with tempfile.TemporaryDirectory(prefix="autoposter-check-", dir=path.parent) as folder:
            # SQLite's transaction context does not close its connection. Windows
            # requires the handle to be closed before the temporary file is removed.
            with closing(sqlite3.connect(str(Path(folder) / "check.db"))) as db:
                with db:
                    db.execute("CREATE TABLE check_write (value INTEGER)")
                    db.execute("INSERT INTO check_write VALUES (1)")
        add("local_write", "passed", "项目配置目录可写，临时 SQLite 可用；检查文件已清理。")
    except Exception:
        add("local_write", "failed", "项目目录不可写或 SQLite 不可用：将项目移到可写目录。")
    assets = Path(__file__).parent / "web"
    if all((assets / name).is_file() for name in ("index.html", "app.js", "style.css")):
        add("web_assets", "passed", "控制台页面资源完整。")
    else:
        add("web_assets", "failed", "页面资源不完整：重新解压完整项目。")
    driver = importlib.util.find_spec("psycopg") is not None
    add(
        "postgres_driver",
        "passed" if driver else "pending",
        "PostgreSQL 驱动已安装；未验证数据库连接。"
        if driver
        else "离线界面无需 PostgreSQL 驱动；准备真实联调时安装 requirements.txt。",
        required=False,
    )
    if cfg:
        editorial_ready = bool(cfg["editorial"]["topics"]) and (
            cfg["editorial"]["audience"] != "填写目标受众"
        )
        add(
            "editorial",
            "passed" if editorial_ready else "pending",
            "主题和受众已填写；内容质量仍需联调。"
            if editorial_ready
            else "主题或受众尚未填写，可在运营设置中修改；不影响离线演练。",
            required=False,
        )
        enabled = sum(bool(s.get("enabled")) for s in cfg["sources"])
        add(
            "sources",
            "passed" if enabled else "pending",
            f"已配置 {enabled} 个启用来源；本次没有读取网络素材。"
            if enabled
            else "信息源尚未启用；离线演练使用虚构素材。",
            required=False,
        )
    return {
        "mode": "offline",
        "platform": platform.system(),
        "architecture": platform.machine(),
        "offline_ready": not any(c["required"] and c["state"] == "failed" for c in checks),
        "checks": checks,
        "environment_file_read": False,
        "accounts_checked": False,
        "network_calls": 0,
        "billable_calls": 0,
        "real_posts": 0,
        "note": "自检只验证本地启动条件，不证明云端部署或真实 API 可用。",
    }
