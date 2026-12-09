"""Save an X public-data reading token locally; never send it or enable sampling."""

import getpass
import os
import re
import sys
import warnings
from pathlib import Path
from urllib.parse import unquote

from .ai_connection import CredentialsError, env_lines
from .security import atomic_write, local_file_lock

TOKEN_ENV = "SOURCE_X_BEARER_TOKEN"
TOKEN_MESSAGE = "读取凭据格式无效：只输入完整Bearer Token，不要输入Bearer前缀、空格或换行。"
TOKEN_CHARS = re.compile(r"(?:[A-Za-z0-9._~+/=-]|%[0-9A-Fa-f]{2})+")
DECODED_CHARS = re.compile(r"[A-Za-z0-9._~+/=-]+")


def validate_token(token):
    """Recognize ordinary and URL-encoded bearer syntax without returning the token."""
    if (
        not isinstance(token, str)
        or not 20 <= len(token) <= 4096
        or not TOKEN_CHARS.fullmatch(token)
        or not DECODED_CHARS.fullmatch(unquote(token))
    ):
        raise CredentialsError(TOKEN_MESSAGE)


def prompt_token():
    if not sys.stdin.isatty():
        raise CredentialsError("请在本机交互式终端隐藏输入；不接受管道或命令参数中的凭据。")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            token = getpass.getpass("粘贴X读取用Bearer Token（输入隐藏），然后按回车：")
        except (getpass.GetPassWarning, EOFError):
            raise CredentialsError("终端无法安全隐藏输入，已取消；请使用Mac终端。") from None
    validate_token(token)
    return token


def _checked_path(path):
    path = Path(path)
    if ".." in path.parts:
        raise CredentialsError("凭据路径不能包含上级目录跳转。")
    for item in (path, *path.absolute().parents):
        if item.is_symlink():
            raise CredentialsError("拒绝读写符号链接凭据路径。")
    if path.exists() and (
        not path.is_file() or path.stat().st_nlink != 1
    ):
        raise CredentialsError("凭据文件或锁文件类型异常，未修改原文件。")
    if path.parent.exists() and not path.parent.is_dir():
        raise CredentialsError("凭据目录类型异常，未修改原文件。")
    return path


def store_token(path, token):
    """Change only SOURCE_X_BEARER_TOKEN using the shared private credential lock."""
    validate_token(token)
    path = _checked_path(path)
    lock_path = _checked_path(str(path) + ".credentials.lock")
    # Check the existing credential file before creating directories or a lock.
    env_lines(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    _checked_path(path)
    with local_file_lock(lock_path) as acquired:
        if not acquired:
            raise CredentialsError("另一个进程正在修改凭据，请稍后重试。")
        _checked_path(path)
        _checked_path(lock_path)
        lines = env_lines(path)
        lines = [line for line in lines if line.strip().partition("=")[0].strip() != TOKEN_ENV]
        lines.append(TOKEN_ENV + "=" + token)
        atomic_write(path, "\n".join(lines) + "\n", mode=0o600)
    return {
        "status": "local_saved_unverified",
        "token_saved": True,
        "authentication_verified": False,
        "api_access_verified": False,
        "network_requests_attempted": 0,
        "billable_requests_attempted": 0,
        "sampling_enabled_by_this_action": False,
        "tracker_controls_changed": False,
        "publish_controls_changed": False,
        "cloud_credentials_changed": False,
    }


def save_from_prompt(path=".env", *, prompt=None):
    """Return fixed diagnostics only; token and filesystem exceptions never enter logs."""
    try:
        token = (prompt or prompt_token)()
        result = store_token(path, token)
        result["environment_override_present"] = bool(
            os.environ.get(TOKEN_ENV) and os.environ[TOKEN_ENV] != token
        )
        result["message"] = "已仅保存本机X读取凭据；尚未验证认证、访问资格或余额，追踪开关未改变。"
        return result
    except KeyboardInterrupt:
        return {"status": "cancelled", "token_saved": False, "message": "操作已取消。"}
    except (OSError, ValueError):
        return {
            "status": "not_saved", "token_saved": False,
            "message": "凭据未保存：检查隐藏输入、普通项目目录、文件格式和权限后重试。",
        }
