"""Explicit local API setup. No Buffer, sources, production database or publish controls."""

import copy
import errno
import getpass
import os
import re
import ssl
import sys
import tempfile
import warnings
from pathlib import Path

from .ai import BOOL, BudgetExceeded, ContentResponseError, OpenAI, obj
from .database import Database
from .local_proxy import openai_http, route_info
from .security import atomic_write, local_file_lock, redact
from .transport import LocalProxyError, RemoteError, network_error_kind
from .util import now_utc

DAILY_TEST_CAP = 0.02
MONTHLY_TEST_CAP = 0.10

NETWORK_MESSAGES = {
    "proxy_unreachable": "本机代理端口无法连接；请确认代理软件正在运行，系统代理端口仍正确。",
    "proxy_tunnel_failed": "本机代理无法建立官方API的HTTPS隧道；核对代理网络及HTTP CONNECT支持，不会回退直连。",
    "proxy_settings_invalid": "代理设置不符合安全要求：只支持127.0.0.1上的有效HTTP代理端口；可显式用--proxy-port指定。",
    "proxy_detection_failed": "无法读取Mac系统代理配置；可用--proxy-port指定本机HTTP端口，或--direct检查直连。",
    "proxy_cloud_not_allowed": "GitHub Actions使用云端直连；不能指定你Mac的本机代理端口。",
    "tls_certificate": "Python的HTTPS证书校验失败；检查当前Python的根证书安装及系统时间，不要关闭证书校验。",
    "tls_handshake": "HTTPS握手失败；检查当前网络及Python的TLS配置。",
    "dns_failed": "无法解析官方API域名；检查系统DNS及网络连接。",
    "dns_empty": "DNS没有返回可用地址；请检查系统DNS。",
    "dns_result_limit": "DNS返回的地址数量异常，已停止连接。",
    "non_public_dns": "系统DNS返回非公网地址，安全检查已阻止连接；请让网络管理员核对DNS配置。",
    "network_timeout": "官方API连接超时；请检查当前网络，不会自动重发。",
    "connection_refused": "网络连接被拒绝；请检查网络或防火墙设置。",
    "http_protocol": "HTTPS响应协议异常；未确认请求结果。",
    "invalid_json": "接口没有返回有效JSON；可能是网络登录页或异常响应，未确认认证。",
    "network_unconfirmed": "网络请求结果未获确认；请先运行 diagnose-ai 进行无密钥诊断。",
}


class CredentialsError(ValueError):
    pass


def validate_key(key):
    if not isinstance(key, str) or not re.fullmatch(r"sk-[A-Za-z0-9_-]{16,512}", key):
        raise CredentialsError("API密钥格式无效：只输入完整Platform API Key，不要输入Bearer前缀。")
    return key


def prompt_key():
    if not sys.stdin.isatty():
        raise CredentialsError("请在本机交互式终端输入密钥；不接受命令参数、管道或明文回显。")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            key = getpass.getpass("粘贴OpenAI API Key（输入隐藏），然后按回车：").strip()
        except (getpass.GetPassWarning, EOFError):
            raise CredentialsError("终端无法安全隐藏输入，已取消；请改用Mac终端。") from None
    return validate_key(key)


def env_lines(path):
    path = Path(path)
    if path.is_symlink():
        raise CredentialsError("拒绝读写符号链接凭据文件。")
    if not path.exists():
        return []
    if not path.is_file() or path.stat().st_size > 32000:
        raise CredentialsError("本地凭据文件类型或大小异常。")
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        raise CredentialsError("本地凭据文件无法安全读取。") from None
    for line in lines:
        clean = line.strip()
        if not clean or clean.startswith("#"):
            continue
        name, sep, _ = clean.partition("=")
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name.strip()):
            raise CredentialsError("本地凭据文件格式错误，未修改原文件。")
    return lines


def save_key(key, path=".env"):
    validate_key(key)
    path = Path(path)
    with local_file_lock(str(path) + ".credentials.lock") as acquired:
        if not acquired:
            raise CredentialsError("另一个进程正在修改凭据，请稍后重试。")
        lines = env_lines(path)
        lines = [line for line in lines if line.strip().partition("=")[0].strip() != "OPENAI_API_KEY"]
        lines.append("OPENAI_API_KEY=" + key)
        atomic_write(path, "\n".join(lines) + "\n")


def read_key(path=".env"):
    existing = os.environ.get("OPENAI_API_KEY")
    if existing:
        return validate_key(existing), "environment"
    path = Path(path)
    if path.exists() and os.name != "nt" and path.stat().st_mode & 0o077:
        raise CredentialsError("本地凭据文件权限过宽：请在项目目录运行 chmod 600 .env。")
    key = None
    for line in env_lines(path):
        name, _, value = line.strip().partition("=")
        if name.strip() == "OPENAI_API_KEY" and key is None:
            key = value.strip().strip("\"'")
    if not key:
        raise CredentialsError("尚未配置OpenAI API Key，请先运行 connect-ai。")
    return validate_key(key), "local_file"


def base_result(cfg):
    return {
        "model": cfg["ai"]["model"],
        "authentication_verified": False,
        "inference_verified": False,
        "key_saved": False,
        "billable_requests_attempted": 0,
        "public_posts_created": 0,
        "buffer_accessed": False,
        "production_database_accessed": False,
        "publish_controls_changed": False,
    }


def runtime_context():
    """No environment values, account details, credentials or .env reads."""
    certificate_command = Path(
        f"/Applications/Python {sys.version_info.major}.{sys.version_info.minor}/Install Certificates.command"
    )
    official_mac_python = sys.platform == "darwin" and sys.base_prefix.startswith(
        "/Library/Frameworks/Python.framework/Versions/"
    )
    return {
        "python_version": ".".join(str(x) for x in sys.version_info[:3]),
        "python_executable": redact(sys.executable),
        "platform": sys.platform,
        "proxy_environment_present": any(os.environ.get(name) for name in (
            "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy",
        )),
        "environment_proxies_used": False,
        "certificate_install_command": str(certificate_command)
        if official_mac_python and certificate_command.is_file() else None,
    }


def local_failure(error, stage):
    if isinstance(error, LocalProxyError):
        return error.code, NETWORK_MESSAGES[error.code]
    if isinstance(error, ssl.SSLError):
        code = network_error_kind(error)
        return code, NETWORK_MESSAGES[code]
    if isinstance(error, PermissionError) or getattr(error, "errno", None) in (
        errno.EACCES, errno.EPERM, errno.EROFS,
    ):
        return "local_permission", "本地目录或文件没有读写权限；请把完整项目放在你可写的普通文件夹中，不要用sudo运行。"
    if getattr(error, "errno", None) in (errno.ENOSPC, getattr(errno, "EDQUOT", -1)):
        return "local_disk_full", "本地磁盘空间或配额不足，无法安全保存；旧凭据未被覆盖。"
    if isinstance(error, ValueError):
        return "validation_failed", "本地设置或连接参数未通过校验；请运行本地doctor检查配置。"
    if stage in ("credential_target_check", "credential_read", "credential_save"):
        return "credential_file_error", "本地凭据文件操作失败；请检查项目目录、文件占用及权限，旧文件未被主动覆盖。"
    return "local_io_error", "本地I/O操作失败；请先运行 diagnose-ai 获取无密钥诊断结果。"


def apply_failure(result, error, stage, status):
    if isinstance(error, RemoteError):
        code = error.kind if error.kind in NETWORK_MESSAGES else (
            "http_" + str(error.status) if error.status else "network_unconfirmed"
        )
        result.update(http_status=error.status)
        message = remote_failure(error)
    elif isinstance(error, CredentialsError):
        code, message = "credentials_invalid", redact(str(error))
    else:
        code, message = local_failure(error, stage)
    result.update(status=status, error_code=code, failure_stage=stage, message=message)


def remote_failure(error):
    if error.kind in NETWORK_MESSAGES:
        return NETWORK_MESSAGES[error.kind]
    messages = {
        400: "请求参数被拒绝，请核对接口设置。",
        401: "API认证失败：密钥可能无效或已撤销。",
        403: "请求权限不足或服务访问被拒绝：核对项目、模型及Models读取权限。",
        404: "所选模型不存在或此项目无法访问；未自动更换模型。",
        429: "额度、余额或速率限制导致请求被拒绝；请核对Platform账单和限制，不会自动重试。",
    }
    return messages.get(error.status, "请求未获确认：检查网络或服务状态；不会自动重复提交。")


def verify_model(key, cfg, http):
    model = cfg["ai"]["model"]
    result, _ = http.json(
        "https://api.openai.com/v1/models/" + model,
        headers={"Authorization": "Bearer " + key},
        safe_read=True,
        attempts=1,
    )
    if not isinstance(result, dict) or result.get("id") != model or result.get("object") != "model":
        raise CredentialsError("模型信息响应不符合预期，未确认模型访问。")


def connect(cfg, path=".env", http=None, prompt=None, *, proxy_port=None, direct=False):
    result = base_result(cfg)
    result["runtime"] = runtime_context()
    stage = "network_settings"
    try:
        http = http if http is not None else openai_http(local_port=proxy_port, direct=direct)
        result["route"] = route_info(http)
        stage = "credential_input"
        key = (prompt or prompt_key)()
        validate_key(key)
        stage = "credential_target_check"
        env_lines(path)  # Reject unsafe target before sending the key anywhere.
        stage = "model_verification"
        verify_model(key, cfg, http)
        result["authentication_verified"] = True
        stage = "credential_save"
        save_key(key, path)
        result.update(
            status="connected_readonly", key_saved=True,
            environment_override_present=bool(os.environ.get("OPENAI_API_KEY") and os.environ["OPENAI_API_KEY"] != key),
            message="API认证与模型信息已核验，密钥已保存。本次未调用付费生成；实际推理尚未验证。",
        )
    except (RemoteError, OSError, ValueError) as error:
        apply_failure(result, error, stage, "not_connected")
    except KeyboardInterrupt:
        result.update(status="cancelled", message="操作已取消，没有启用发布。")
    return result


def check(cfg, path=".env", *, paid=False, ledger="reports/ai-diagnostics.db", http=None,
          proxy_port=None, direct=False):
    result = base_result(cfg)
    result["runtime"] = runtime_context()
    db = None
    stage = "credential_read"
    try:
        key, origin = read_key(path)
        stage = "network_settings"
        http = http if http is not None else openai_http(local_port=proxy_port, direct=direct)
        result["route"] = route_info(http)
        stage = "model_verification"
        verify_model(key, cfg, http)
        result.update(authentication_verified=True, credential_origin=origin)
        if not paid:
            result.update(status="verified_readonly", message="认证与模型信息核验通过；未验证实际推理或可用余额。")
            return result
        # This account-only test does not require or mutate a production database.
        # The persistent diagnostic ledger keeps charges and uncertain requests.
        test_cfg = copy.deepcopy(cfg)
        budget_limits_enabled = cfg["ai"].get("budget_limits_enabled", True) is not False
        if budget_limits_enabled:
            test_cfg["ai"]["daily_budget_usd"] = min(cfg["ai"]["daily_budget_usd"], DAILY_TEST_CAP)
            test_cfg["ai"]["monthly_budget_usd"] = min(cfg["ai"]["monthly_budget_usd"], MONTHLY_TEST_CAP)
        test_cfg["ai"]["reasoning_effort"] = "low" if cfg["ai"]["model"] == "gpt-6.1-sol" else None
        test_cfg["ai"]["stage_output_tokens"] = {"connection_test": 256}
        test_cfg["ai"]["max_output_tokens"] = 256
        stage = "diagnostic_ledger"
        db = Database("sqlite:///" + str(Path(ledger)), initialize=True)
        now = now_utc()
        month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        result.update(
            budget_limits_enabled=budget_limits_enabled,
            diagnostic_daily_cap_usd=test_cfg["ai"]["daily_budget_usd"] if budget_limits_enabled else None,
            diagnostic_monthly_cap_usd=test_cfg["ai"]["monthly_budget_usd"] if budget_limits_enabled else None,
        )
        with db.lock() as acquired:
            if not acquired:
                raise BudgetExceeded()
            pending = db.rows("SELECT id FROM api_usage WHERE provider='openai' AND result='reserved'")
            if pending:
                result["prior_unresolved_request_count"] = len(pending)
                raise BudgetExceeded("unresolved_previous_test")
            client = OpenAI(key, http, db, test_cfg)
            calls_before = db.api_total("openai", month)["calls"]
            stage = "inference_test"
            try:
                value = client.call(
                    "connection_test", "Return exactly the object {\"connected\": true}.",
                    {"purpose": "Minimal connectivity test; no news or account data."},
                    obj({"connected": BOOL}), now,
                )
            finally:
                total = db.api_total("openai", month)
                result["billable_requests_attempted"] = total["calls"] - calls_before
                result["diagnostic_month_reserved_or_charged_usd"] = total["cost"]
            if value != {"connected": True}:
                raise ContentResponseError()
        result.update(status="verified_inference", inference_verified=True, message="最小Responses生成测试通过；未生成或发布任何社交帖子。")
    except (RemoteError, CredentialsError) as error:
        apply_failure(result, error, stage, "verification_failed")
    except BudgetExceeded as error:
        result.update(status="test_budget_blocked", budget_block_reason=error.reason,
                      message=("之前诊断请求可能已计费，请先核对用量；保留账本且不重复调用。"
                               if error.reason == "unresolved_previous_test" else
                               "本地诊断预算、冷却或任务锁限制，已停止，不会上调预算。"))
    except ContentResponseError:
        result.update(status="inference_unconfirmed", message="生成结果截断、结构不符或usage缺失；可能已计费，保留账本且不自动重试。")
    except (OSError, ValueError) as error:
        apply_failure(result, error, stage, "verification_failed")
    finally:
        if db:
            db.close()
    return result


def diagnose(cfg, *, directory=".", http=None, proxy_port=None, direct=False):
    """Explicit, keyless GET using the same TLS/DNS policy as authenticated calls."""
    result = base_result(cfg)
    result.update(
        runtime=runtime_context(), credentials_read=False, authentication_sent=False,
        https_response_received=False, directory_writable=False,
    )
    stage = "directory_write_check"
    try:
        # No secret file is opened or modified. Temporary empty write is cleaned up.
        with tempfile.TemporaryFile(dir=directory) as handle:
            handle.flush()
            os.fsync(handle.fileno())
        result["directory_writable"] = True
    except (OSError, ValueError) as error:
        apply_failure(result, error, stage, "diagnostic_failed")
        return result
    stage = "network_settings"
    try:
        http = http if http is not None else openai_http(local_port=proxy_port, direct=direct)
        result["route"] = route_info(http)
        stage = "keyless_https_check"
        http.request(
            "https://api.openai.com/v1/models/" + cfg["ai"]["model"],
            safe_read=True, attempts=1,
        )
        result.update(status="https_reachable", https_response_received=True, http_status=200,
                      message="官方HTTPS请求已返回；本次没有发送密钥，未验证认证或模型生成。")
    except RemoteError as error:
        if 100 <= error.status <= 599:
            result.update(status="https_reachable", https_response_received=True,
                          http_status=error.status,
                          message=f"官方HTTPS地址返回HTTP {error.status}；无密钥请求被拒绝可能是正常现象，未验证认证或实际生成。")
        else:
            apply_failure(result, error, stage, "diagnostic_failed")
    except (OSError, ValueError) as error:
        apply_failure(result, error, stage, "diagnostic_failed")
    return result
