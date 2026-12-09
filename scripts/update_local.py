"""Resolve and update a local project offline. Never read credentials or ledgers."""

import argparse
import copy
import hashlib
import json
import os
import shutil
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from xautoposter.config import validate  # noqa: E402
from xautoposter.security import local_file_lock  # noqa: E402
from xautoposter.source_migrations import migrate_stock_cloudflare  # noqa: E402

FORBIDDEN = {".env", ".x-reader.env", ".venv", ".venv-x-reader", "reports", "upgrade-backups", ".git", "build", "dist", "__pycache__"}
VERSION = "1.6.3"
MAX_PACKAGE_FILES = 600
OLD_MICROSOFT_RSS = "https://news.microsoft.com/zh-cn/feed/"
PROJECT_MARKERS = ("pyproject.toml", "config/settings.json", "xautoposter/cli.py")
# Only these retired project files may be removed by an incoming manifest.
# Runtime reports, databases, credentials and backups are never removal targets.
RETIRED_COMMENT_FILES = frozenset({
    ".github/workflows/discovery-assistant.yml",
    ".github/workflows/discovery-cloud.yml",
    ".github/workflows/discovery-console-release.yml",
    "cloud-console/assets/discovery.css",
    "cloud-console/assets/discovery.html",
    "cloud-console/assets/discovery.js",
    "cloud-console/discovery-console.mjs",
    "cloud-console/discovery-worker.mjs",
    "cloud-console/tests/discovery-assets-runtime.test.mjs",
    "cloud-console/tests/discovery-scope.test.mjs",
    "cloud-console/tests/discovery-ui.test.mjs",
    "cloud-console/tests/discovery.test.mjs",
    "config/discovery-assistant.json",
    "config/discovery-scope.json",
    "deploy/comment_candidates.py",
    "deploy/x-comment-candidates.service",
    "deploy/x-comment-candidates.timer",
    "docs/DISCOVERY_ASSISTANT.md",
    "docs/DISCOVERY_CLOUD.md",
    "docs/INTERACTION_REVIEW.md",
    "tests/test_candidate_pacing.py",
    "tests/test_comment_candidate_worker.py",
    "tests/test_discovery_assistant.py",
    "tests/test_discovery_batch_eligibility.py",
    "tests/test_discovery_cloud.py",
    "tests/test_discovery_interactions.py",
    "tests/test_discovery_preflight.py",
    "tests/test_discovery_primary_documents.py",
    "tests/test_discovery_prompt.py",
    "tests/test_discovery_run_limit.py",
    "tests/test_discovery_scope.py",
    "xautoposter/discovery_ai.py",
    "xautoposter/discovery_assistant.py",
    "xautoposter/discovery_cloud.py",
    "xautoposter/discovery_interactions.py",
    "xautoposter/discovery_scope.py",
})


def project_path(path):
    """Validate a known project path without opening configuration or runtime data."""
    path = Path(path).absolute()
    for component in (path, *path.parents):
        if component.is_symlink():
            raise ValueError("Symlink target")
    if not path.is_dir():
        raise ValueError("Existing project not found")
    if not all(safe_path(path, name).is_file() for name in PROJECT_MARKERS):
        raise ValueError("Target is not an existing project")
    return path.resolve()


def resolve_target(source=ROOT, target=None, *, home=None):
    """Use only the explicit path, installed root, sibling, or legacy Desktop root."""
    if target is not None:
        return project_path(target)
    source = Path(source).absolute()
    candidates = []
    if source.name == "x-autoposter":
        candidates.append(source)
    candidates.append(source.parent / "x-autoposter")
    candidates.append(Path(home if home is not None else Path.home()) / "Desktop/x-autoposter")
    checked = set()
    for candidate in candidates:
        if candidate in checked:
            continue
        checked.add(candidate)
        if candidate.exists() or candidate.is_symlink():
            return project_path(candidate)
    raise ValueError("Existing project not found in supported locations")


def migrated_config(current, incoming):
    """Keep operator preferences; repair only known legacy stock RSS URLs."""
    validate(current)
    validate(incoming)
    if "content_policy" not in current["editorial"]:
        # Pre-editorial releases receive the user's already-approved account setup.
        return incoming, "apply_editorial_setup"
    result = copy.deepcopy(current)
    replacement = next((source for source in incoming["sources"] if source["id"] == "microsoft-cn"), None)
    if replacement:
        for source in result["sources"]:
            if source["id"] == "microsoft-cn" and source["kind"] == "rss" and source["url"] == OLD_MICROSOFT_RSS:
                for field in ("url", "allowed_domains", "note"):
                    source[field] = replacement[field]
    for source in result["sources"]:
        migrate_stock_cloudflare(source)
    validate(result)
    return result, "preserve_preferences_and_update_stock_rss"


def safe_path(root, name):
    relative = PurePosixPath(name)
    if (
        not name or relative.is_absolute() or "\\" in name
        or any(part in (".", "..", *FORBIDDEN) for part in relative.parts)
        or any(part.startswith(".env") and part != ".env.example" for part in relative.parts)
        or any(part.startswith(".x-reader.env") for part in relative.parts)
        or relative.suffix in (".db", ".sqlite", ".sqlite3", ".pyc")
    ):
        raise ValueError("Unsafe update path")
    path = root
    for part in relative.parts:
        path = path / part
        if path.is_symlink():
            raise ValueError("Symlink update path")
    return path


def write_bytes(path, data, mode):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".upgrade-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            if hasattr(os, "fchmod"):
                os.fchmod(handle.fileno(), mode)
            else:
                os.chmod(temporary, mode)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def update(source, target):
    source, target = Path(source).absolute(), project_path(target)
    if source.resolve() == target.resolve():
        return {"status": "already_in_new_folder", "credentials_read": False, "api_calls": 0}
    manifest_path = safe_path(source, "docs/FILE_MANIFEST.json")
    manifest_data = manifest_path.read_bytes()
    manifest = json.loads(manifest_data)
    if manifest.get("version") != VERSION or manifest.get("credentials_included") is not False:
        raise ValueError("Unexpected update manifest")
    rows = manifest["files"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_PACKAGE_FILES:
        raise ValueError("Invalid update size")
    names, prepared = set(), []
    for row in rows:
        name = row["path"]
        if name in names:
            raise ValueError("Duplicate update path")
        names.add(name)
        src, dst = safe_path(source, name), safe_path(target, name)
        data = src.read_bytes()
        if len(data) != row["bytes"] or hashlib.sha256(data).hexdigest() != row["sha256"]:
            raise ValueError("Update integrity check failed")
        if dst.exists() and not dst.is_file():
            raise ValueError("Update destination is not a regular file")
        prepared.append((name, dst, data, 0o755 if name.endswith(".command") else 0o600))
    removed = manifest.get("removed_files", [])
    if not isinstance(removed, list) or len(removed) > len(RETIRED_COMMENT_FILES):
        raise ValueError("Invalid removal list")
    removals = []
    for name in removed:
        if not isinstance(name, str) or name not in RETIRED_COMMENT_FILES or name in names:
            raise ValueError("Unapproved or duplicate removal path")
        names.add(name)
        src, dst = safe_path(source, name), safe_path(target, name)
        if src.exists():
            raise ValueError("Removed file is still in update source")
        if dst.exists() and not dst.is_file():
            raise ValueError("Removal destination is not a regular file")
        removals.append((name, dst))
    incoming_config = json.loads(safe_path(source, "config/settings.json").read_text(encoding="utf-8"))
    validate(incoming_config)
    prepared.append(("docs/FILE_MANIFEST.json", safe_path(target, "docs/FILE_MANIFEST.json"), manifest_data, 0o600))
    backup_parent = safe_path(target, "upgrade-backups-placeholder").with_name("upgrade-backups")
    if backup_parent.is_symlink():
        raise ValueError("Symlink backup directory")
    with local_file_lock(str(safe_path(target, "config/settings.json")) + ".console.lock") as acquired:
        if not acquired:
            raise ValueError("Configuration is being saved; close the console and retry")
        # Read after acquiring the console's lock so an intervening save cannot be lost.
        current_config = json.loads(safe_path(target, "config/settings.json").read_text(encoding="utf-8"))
        config, config_mode = migrated_config(current_config, incoming_config)
        prepared = [(name, dst, (json.dumps(config, ensure_ascii=False, indent=2) + "\n").encode() if name == "config/settings.json" else data, mode) for name, dst, data, mode in prepared]
        tag = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
        backup = backup_parent / ("before-v" + VERSION + "-" + tag)
        backup.mkdir(parents=True, mode=0o700)
        previous = []
        # Backup every changed regular code/config file before starting the first write.
        for name, dst in [(name, dst) for name, dst, _, _ in prepared] + removals:
            safe_path(target, name)
            existed = dst.exists()
            if existed and not dst.is_file():
                raise ValueError("Update destination is not a regular file")
            if existed:
                saved = backup / name
                saved.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(dst, saved)
                saved.chmod(0o600)
            previous.append((dst, backup / name if existed else None, dst.stat().st_mode & 0o777 if existed else 0o600))
        try:
            for name, dst, data, mode in prepared:
                safe_path(target, name)  # Recheck before the atomic replacement.
                write_bytes(dst, data, mode)
            removed_count = 0
            for name, dst in removals:
                safe_path(target, name)
                if dst.exists():
                    if not dst.is_file():
                        raise ValueError("Removal destination is not a regular file")
                    dst.unlink()
                    removed_count += 1
        except Exception:
            for dst, saved, mode in reversed(previous):
                if saved is None:
                    dst.unlink(missing_ok=True)
                else:
                    write_bytes(dst, saved.read_bytes(), mode)
            raise
    prior_urls = {s["id"]: s["url"] for s in current_config["sources"] if "url" in s}
    migrated = [s["id"] for s in config["sources"] if s["id"] in {"microsoft-cn", "cloudflare-changelog"} and s["id"] in prior_urls and s["url"] != prior_urls[s["id"]]]
    return {"status": "updated", "version": VERSION, "files_updated": len(prepared), "files_removed": removed_count, "configuration_mode": config_mode, "stock_rss_urls_migrated": migrated, "credentials_read": False, "ledgers_changed": False, "api_calls": 0, "backup_folder": str(backup)}


def main(argv=None):
    parser = argparse.ArgumentParser(description="离线更新本机项目，保留密钥、虚拟环境和全部账本")
    parser.add_argument("--target", type=Path, help="显式指定已有项目；优先于当前、相邻和旧桌面项目")
    parser.add_argument("--resolve-target", action="store_true", help="只输出已安装项目的绝对路径；不更新任何文件")
    args = parser.parse_args(argv)
    try:
        target = resolve_target(ROOT, args.target)
        if args.resolve_target:
            print(target, flush=True)
            return 0
        result = update(ROOT, target)
    except Exception:
        print("未找到可安全使用的完整项目。请核对当前或相邻 x-autoposter，或用 --target 指定原项目；未调用任何 API。", file=sys.stderr, flush=True)
        return 2
    if result["status"] == "updated":
        print("已更新本机 x-autoposter 到 v" + VERSION + "。原 API 密钥、reports 账本和 .venv 已保留。", flush=True)
        print("运营偏好与预算保留；仅修正匹配旧默认配置的微软/Cloudflare RSS，自定义地址和来源开关保留。", flush=True)
        if result["stock_rss_urls_migrated"]:
            print("默认 RSS 地址已修正：" + "、".join(result["stock_rss_urls_migrated"]), flush=True)
        print("代码与配置备份：" + result["backup_folder"], flush=True)
        if result["files_removed"]:
            print("已移除评论专用文件 " + str(result["files_removed"]) + " 个，原件保存在上述备份内。", flush=True)
        print("现在可到原项目双击 start-mac.command 查看新设置；不会启用发布。", flush=True)
    else:
        print("当前即为已安装项目，无需复制。将使用此目录中的配置和账本。", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
