"""Local Buffer onboarding and exactly-one connectivity post per selected X channel.

No OpenAI, production DB, scheduler or queue-control mutation. Credentials stay
on the Mac. Durable sending state survives timeout/interruption; only read-only
reconciliation may follow an uncertain mutation.
"""

import getpass
import json
import os
import re
import sqlite3
import sys
import warnings
from datetime import timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .ai import BudgetExceeded
from .ai_connection import CredentialsError, NETWORK_MESSAGES, env_lines
from .buffer import AmbiguousDelivery, Buffer, DefinitiveRejection, QueueFull
from .database import Database
from .local_proxy import buffer_http, buffer_route_info
from .publication import matches_publication
from .security import atomic_write, local_file_lock, sensitive
from .transport import LocalProxyError, RemoteError
from .util import digest, iso, now_utc, parse_date, weighted_length

TEST_TEXT = "【发布链路测试】正在验证程序→Buffer→X的连接与发布流程。这是一条测试帖。正式内容将附来源，并区分事实与判断。"
CREDENTIAL_NAMES = ("BUFFER_API_KEY", "BUFFER_ORGANIZATION_ID", "BUFFER_CHANNEL_ID")


def validate_token(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_./+=-]{20,4096}", value):
        raise CredentialsError("Buffer密钥格式无效；只粘贴API Key，不加Bearer前缀。")
    return value


def prompt_token():
    if not sys.stdin.isatty():
        raise CredentialsError("请在本机交互终端隐藏输入Buffer密钥；不接受管道或命令参数。")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            value = getpass.getpass("粘贴Buffer API Key（输入隐藏），然后按回车：").strip()
        except (getpass.GetPassWarning, EOFError):
            raise CredentialsError("无法安全隐藏输入；请改用Mac终端。") from None
    return validate_token(value)


def choose_channel(channels):
    if not sys.stdin.isatty():
        raise CredentialsError("请在本机交互终端选择要连接的X账号。")
    for number, channel in enumerate(channels, 1):
        print(f"{number}. X @{channel['name']} · {channel['organization_name']}")
    try:
        value = input("输入目标X账号对应的数字，然后按回车：").strip()
    except EOFError:
        raise CredentialsError("未选择X账号。") from None
    if not value.isdecimal() or not 1 <= int(value) <= len(channels):
        raise CredentialsError("账号序号无效，未保存或发帖。")
    return channels[int(value) - 1]


def check_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", value):
        raise ValueError("Invalid Buffer identifier")
    return value


def check_label(value):
    if not isinstance(value, str) or not value or any(not ch.isprintable() for ch in value):
        raise ValueError("Unsafe channel label")
    return value[:100]


def local_credentials(path):
    path = Path(path)
    if path.exists() and os.name != "nt" and path.stat().st_mode & 0o077:
        raise CredentialsError("凭据权限过宽，请在原项目运行 chmod 600 .env。")
    values = {}
    for line in env_lines(path):
        name, sep, value = line.strip().partition("=")
        if sep and name.strip() in CREDENTIAL_NAMES:
            if name.strip() in values:
                raise CredentialsError("Buffer凭据重复，未调用API。")
            values[name.strip()] = value.strip().strip("\"'")
    if set(values) != set(CREDENTIAL_NAMES):
        raise CredentialsError("先运行connect-buffer.command连接Buffer。")
    return (validate_token(values["BUFFER_API_KEY"]), check_id(values["BUFFER_ORGANIZATION_ID"]),
            check_id(values["BUFFER_CHANNEL_ID"]))


def save_credentials(path, key, organization, channel):
    validate_token(key)
    check_id(organization)
    check_id(channel)
    with local_file_lock(str(path) + ".credentials.lock") as acquired:
        if not acquired:
            raise CredentialsError("另一个进程正在修改凭据，请稍后重试。")
        lines = [line for line in env_lines(path)
                 if line.strip().partition("=")[0].strip() not in (*CREDENTIAL_NAMES, "AUTOPOST_ENABLED")]
        lines += ["BUFFER_API_KEY=" + key, "BUFFER_ORGANIZATION_ID=" + organization,
                  "BUFFER_CHANNEL_ID=" + channel, "AUTOPOST_ENABLED=false"]
        atomic_write(path, "\n".join(lines) + "\n")


def open_ledger(root):
    directory = Path(root) / "reports"
    if directory.is_symlink():
        raise ValueError("Refusing linked reports directory")
    directory.mkdir(exist_ok=True)
    path = directory / "buffer-live-test.db"
    if path.is_symlink():
        raise ValueError("Refusing linked ledger")
    if not path.exists():
        atomic_write(path, "")
    if os.name != "nt" and path.stat().st_mode & 0o077:
        raise ValueError("Private ledger permissions required")
    db = Database("sqlite:///" + str(path), initialize=True)
    try:
        with db.transaction():
            db.execute("""CREATE TABLE IF NOT EXISTS buffer_connectivity_tests (
                test_key TEXT PRIMARY KEY, organization_id TEXT NOT NULL, channel_id TEXT NOT NULL,
                text TEXT NOT NULL, due_at TEXT NOT NULL, status TEXT NOT NULL,
                buffer_post_id TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                quote_id TEXT)""")
            # This private SQLite ledger predates native quotes. Existing rows
            # describe ordinary posts and retain that identity during recovery.
            columns = {column["name"] for column in db.rows("PRAGMA table_info(buffer_connectivity_tests)")}
            if "quote_id" not in columns:
                db.execute("ALTER TABLE buffer_connectivity_tests ADD COLUMN quote_id TEXT")
    except BaseException:
        db.close()
        raise
    return db


def base_result():
    return {"tool_version": "1.0.0", "status": "not_started", "buffer_authenticated": False,
            "credentials_saved": False, "openai_accessed": False, "ai_billable_calls": 0,
            "production_database_accessed": False, "automation_enabled": False,
            "create_requests_this_execution": 0, "maximum_create_requests": 1,
            "publication_confirmed_by_buffer": False, "public_posts_verified_directly": 0}


class CountedHTTP:
    def __init__(self, http, result):
        self.http, self.result = http, result

    def json(self, url, **kwargs):
        query = kwargs.get("payload", {}).get("query", "")
        if query.lstrip().startswith("mutation") and "createPost" in query:
            if self.result["create_requests_this_execution"] >= 1:
                raise ValueError("One-create limit reached")
            self.result["create_requests_this_execution"] += 1
        return self.http.json(url, **kwargs)


def fail(result, error, stage):
    code = error.code if isinstance(error, LocalProxyError) else (
        (error.kind or "http_" + str(error.status)) if isinstance(error, RemoteError) else (
        "credentials_invalid" if isinstance(error, CredentialsError) else "local_or_response_error")
    )
    message = str(error) if isinstance(error, CredentialsError) else (
        NETWORK_MESSAGES.get(code) if code != "network_unconfirmed" else None)
    if code in ("http_401", "http_403"):
        message = "Buffer认证或权限未通过。检查Key有效期、已验证邮箱和accountRead/postsRead/postsWrite权限。"
    message = message or "连接未完成。核对Buffer密钥权限、X授权和网络；不会自动重试发布。"
    result.update(status="connection_failed", failure_stage=stage, error_code=code, message=message)


def connect(cfg, root, *, http=None, prompt=None, choose=None, clock=now_utc):
    result, db, stage = base_result(), None, "credential_input"
    try:
        key = validate_token((prompt or prompt_token)())
        env_lines(Path(root) / ".env")
        stage = "network_route"
        transport = http if http is not None else buffer_http()
        result["route"] = buffer_route_info(transport)
        stage = "buffer_discovery"
        db = open_ledger(root)
        with local_file_lock(Path(root) / "reports/buffer-live-test.lock") as acquired:
            if not acquired:
                raise BudgetExceeded("lock")
            api = Buffer(key, "", "", CountedHTTP(transport, result), db, cfg, clock=clock)
            organizations = api.discover(clock())["account"]["organizations"]
            if not isinstance(organizations, list) or len(organizations) > 8:
                raise ValueError("Unexpected organization list")
            result["buffer_authenticated"] = True
            channels = []
            for organization in organizations:
                organization_id = check_id(organization["id"])
                found = api.channels(organization_id, clock())["channels"]
                if not isinstance(found, list) or len(found) > 100:
                    raise ValueError("Unexpected channel list")
                for channel in found:
                    if channel["service"] != "twitter":
                        continue
                    item = {**channel, "organization_id": organization_id,
                            "organization_name": check_label(organization["name"])}
                    check_id(item["id"])
                    item["name"] = check_label(item["name"])
                    if sensitive(item) or key in json.dumps(item):
                        raise ValueError("Unsafe channel metadata")
                    channels.append(item)
            if not channels:
                result.update(status="no_x_channel", message=
                    "Buffer已认证，但没有X频道。请在https://account.buffer.com/channels授权目标X账号，再运行本入口。")
                return result
            stage = "channel_selection"
            selected = (choose or choose_channel)(channels)
            if selected not in channels:
                raise ValueError("Unlisted channel selected")
            api.organization, api.channel = selected["organization_id"], selected["id"]
            stage = "channel_verification"
            info = api.channel_info(clock())
            if info["timezone"] != cfg["schedule"]["timezone"]:
                result.update(status="timezone_mismatch", message=
                    "请在Buffer目标频道设置时区为" + cfg["schedule"]["timezone"] + "，然后重新运行连接入口。")
                return result
            stage = "credential_save"
            save_credentials(Path(root) / ".env", key, api.organization, api.channel)
            result.update(status="connected_readonly", credentials_saved=True,
                          channel={"name": selected["name"], "id": api.channel, "organization_id": api.organization,
                                   "timezone": info["timezone"], "isQueuePaused": info["isQueuePaused"]},
                          message="Buffer认证与目标X频道已核验，凭据保存在本机。未发帖；全天自动发布保持关闭。")
    except BudgetExceeded as error:
        result.update(status="request_budget_or_lock_blocked", error_code=error.reason,
                      message="Buffer请求限额、冷却或任务锁限制，已停止。")
    except (CredentialsError, RemoteError, DefinitiveRejection, OSError, ValueError, KeyError, TypeError,
            AttributeError, sqlite3.DatabaseError) as error:
        fail(result, error, stage)
    finally:
        if db:
            db.close()
        result["finished_at_utc"] = iso(clock())
    return result


def same_post(row, post):
    return (isinstance(post, dict) and isinstance(post.get("id"), str) and bool(post["id"])
            and post.get("channelId") == row["channel_id"]
            and matches_publication(post, {"text": row["text"], "quote_id": row.get("quote_id")})
            and parse_date(post.get("dueAt")) == parse_date(row["due_at"]))


def record_remote(db, row, post, result, now):
    if (not isinstance(post, dict) or not isinstance(post.get("id"), str) or not post["id"]
            or post.get("channelId") != row["channel_id"]
            or not matches_publication(post, {"text": row["text"], "quote_id": row.get("quote_id")})
            or (row["buffer_post_id"] and row["buffer_post_id"] != post["id"])):
        raise AmbiguousDelivery()
    status = post.get("status")
    if status not in ("scheduled", "sending", "sent", "error", "draft", "needs_approval"):
        raise AmbiguousDelivery()
    remote_due, sent_at = parse_date(post.get("dueAt")), parse_date(post.get("sentAt"))
    if status == "sent" and (not remote_due or not sent_at):
        raise AmbiguousDelivery()
    # Publish Now may change dueAt after a known post was accepted. Unknown
    # submissions still need the original schedule to identify a unique match.
    if not same_post(row, post) and not (
            row["buffer_post_id"] and status == "sent" and remote_due and sent_at):
        raise AmbiguousDelivery()
    db.execute("UPDATE buffer_connectivity_tests SET buffer_post_id=?,status=?,updated_at=? WHERE test_key=?",
               (post["id"], status, iso(now), row["test_key"]))
    result.update(status=status, buffer_post_id=post["id"], buffer_status=status,
                  scheduled_at_utc=row["due_at"], publication_confirmed_by_buffer=status == "sent",
                  message="Buffer报告已发布；请到目标X账号核对这条测试帖。" if status == "sent" else
                  "已记录Buffer帖子状态；重复运行只查询该帖，不再创建。")
    if status == "sent":
        result.update(sent_at_utc=iso(sent_at), remote_due_at_utc=iso(remote_due))


def smoke(cfg, root, *, publish=False, http=None, clock=now_utc, progress=None):
    result, db, stage = base_result(), None, "local_ledger"
    row, mutation_started = None, False
    try:
        key, organization, channel = local_credentials(Path(root) / ".env")
        stage = "network_route"
        transport = http if http is not None else buffer_http()
        result["route"] = buffer_route_info(transport)
        stage = "local_ledger"
        db = open_ledger(root)
        with local_file_lock(Path(root) / "reports/buffer-live-test.lock") as acquired:
            if not acquired:
                raise BudgetExceeded("lock")
            api = Buffer(key, organization, channel, CountedHTTP(transport, result), db, cfg, clock=clock)
            test_key = digest("buffer-x-connectivity-v1:" + organization + ":" + channel)
            row = db.one("SELECT * FROM buffer_connectivity_tests WHERE test_key=?", (test_key,))
            stage = "channel_verification"
            info = api.channel_info(clock())
            result.update(buffer_authenticated=True, channel_id=channel, test_text=TEST_TEXT)
            if info["timezone"] != cfg["schedule"]["timezone"]:
                raise ValueError("Channel timezone mismatch")
            if row and row["buffer_post_id"]:
                stage = "post_status"
                record_remote(db, row, api.get_post(row["buffer_post_id"], clock()), result, clock())
                return result
            stage = "queue_snapshot"
            snapshot = api.snapshot(clock(), parse_date(row["created_at"]) - timedelta(minutes=2)
                                    if row else clock() - timedelta(days=1))
            if row and row["status"] == "sending":
                matches = [p for p in snapshot["posts"] if same_post(row, p)]
                if len(matches) == 1:
                    record_remote(db, row, matches[0], result, clock())
                    result["reconciled_without_resend"] = True
                else:
                    result.update(status="delivery_unconfirmed", candidate_matches=len(matches),
                                  message="旧提交结果未确认，停止创建；核对Buffer/X，保留账本，禁止直接重发。")
                return result
            if not publish:
                result.update(status="ready_readonly", queue_size=len(snapshot["queue"]),
                              message="只读检查完成。未创建帖子；运行test-x.command才提交一条测试帖。")
                return result
            info = snapshot["channel"]
            if info["timezone"] != cfg["schedule"]["timezone"]:
                raise ValueError("Channel timezone changed")
            if info["isQueuePaused"]:
                result.update(status="queue_paused", message="Buffer频道队列暂停，未提交。请先核对已有队列；不会自动恢复其他帖子。")
                return result
            if len(snapshot["queue"]) >= cfg["buffer"]["queue_capacity"]:
                raise QueueFull()
            due = (clock() + timedelta(minutes=2)).replace(microsecond=0)
            day = due.astimezone(ZoneInfo(cfg["schedule"]["timezone"])).replace(hour=0, minute=0, second=0)
            stage = "daily_posting_limit"
            if api.daily_limits(day, clock())["isAtLimit"]:
                raise QueueFull()
            editorial_cap = cfg["editorial"].get("max_weighted_length")
            if (editorial_cap is not None and weighted_length(TEST_TEXT) > editorial_cap) or sensitive(TEST_TEXT):
                raise ValueError("Test text failed local check")
            if progress:
                progress("目标X频道：" + channel + "\n将公开发布1条：\n" + TEST_TEXT + "\n计划约2分钟后由Buffer发布。")
            now = clock()
            db.execute("""INSERT INTO buffer_connectivity_tests
                (test_key,organization_id,channel_id,text,due_at,status,created_at,updated_at)
                VALUES(?,?,?,?,?,'sending',?,?) ON CONFLICT(test_key) DO UPDATE SET
                due_at=excluded.due_at,status='sending',created_at=excluded.created_at,updated_at=excluded.updated_at""",
                (test_key, organization, channel, TEST_TEXT, iso(due), iso(now), iso(now)))
            row = db.one("SELECT * FROM buffer_connectivity_tests WHERE test_key=?", (test_key,))
            stage, mutation_started = "create_test_post", True
            post = api.create({"text": TEST_TEXT}, due, clock())
            record_remote(db, row, post, result, clock())
    except (QueueFull, DefinitiveRejection) as error:
        if db and row and mutation_started:
            db.execute("UPDATE buffer_connectivity_tests SET status='rejected',updated_at=? WHERE test_key=?",
                       (iso(clock()), row["test_key"]))
        result.update(status="queue_or_daily_limit" if isinstance(error, QueueFull) else "definitively_rejected",
                      message="Buffer限额或明确拒绝，未自动重试。核对报告、权限和频道连接后再处理。")
    except BudgetExceeded as error:
        if db and row and mutation_started:
            db.execute("UPDATE buffer_connectivity_tests SET status='budget_blocked',updated_at=? WHERE test_key=?",
                       (iso(clock()), row["test_key"]))
        result.update(status="request_budget_or_lock_blocked", error_code=error.reason,
                      message="Buffer请求限额、冷却或任务锁限制，已停止。")
    except AmbiguousDelivery:
        result.update(status="delivery_unconfirmed", message="提交或远程状态不确定。保留账本；下次只核对，不直接重发。")
    except (CredentialsError, RemoteError, OSError, ValueError, KeyError, TypeError, AttributeError,
            sqlite3.DatabaseError) as error:
        if mutation_started:
            result.update(status="delivery_unconfirmed", failure_stage=stage,
                          message="提交或落盘未完成确认。保留账本；重复运行只核对，不再次创建。")
        else:
            fail(result, error, stage)
    finally:
        if db:
            db.close()
        result["finished_at_utc"] = iso(clock())
    return result


def save_report(root, result, name):
    if name not in ("buffer-connection", "x-live-test") or (Path(root) / "reports").is_symlink():
        raise ValueError("Invalid report destination")
    atomic_write(Path(root) / "reports" / (name + ".json"), json.dumps(result, ensure_ascii=False, indent=2) + "\n")
