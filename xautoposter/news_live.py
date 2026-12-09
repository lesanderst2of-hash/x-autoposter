"""One real audited news post per channel; independent of unattended production.

AI uses the existing preview ledger and caps. Buffer uses the already-connected
credentials and durable connectivity ledger. An uncertain create is never retried.
"""

import copy
import json
import re
import sqlite3
from datetime import timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .ai import BudgetExceeded
from .ai_connection import CredentialsError
from .buffer import AmbiguousDelivery, Buffer, DefinitiveRejection, QueueFull, media_input_rejected
from .buffer_connection import CountedHTTP, base_result, fail, local_credentials, open_ledger, record_remote, same_post
from .config import load as load_config
from .local_proxy import buffer_http, buffer_route_info
from .media import select_post_media
from .news_approval import ApprovalError, encoded, load as load_approval, validate as validate_approval
from .news_preview import collection_summary, run_preview, save_report as save_preview_report
from .publication import pin_publication, publication_for, remote_quote_id, x_status_id
from .scheduling import slots_between
from .security import atomic_write, local_file_lock
from .transport import RemoteError
from .util import canonical_url, digest, iso, now_utc, parse_date, similarity


class PublicationBlocked(ValueError):
    def __init__(self, reason):
        super().__init__("News publication preflight blocked")
        self.reason = reason


class _NewsCountedHTTP(CountedHTTP):
    """One new post; one exact text-only correction after a proven media rejection.

    Connectivity tests retain their one-request transport. This exception is
    local to approved news and cannot retry a timeout, ambiguous response,
    changed text/channel/schedule, or a third create attempt.
    """

    def __init__(self, http, result):
        super().__init__(http, result)
        self._correction = None

    def assert_media_fallback_allowed(self):
        # Manual news publishing has already passed its private approval and
        # provider queue checks. Its separate ledger's automation pause is not
        # an authorization switch for this single, explicitly requested post.
        if self.result["create_requests_this_execution"] != 1 or self._correction is None:
            raise BudgetExceeded("source_media_retry_not_authorized")

    def json(self, url, **kwargs):
        payload = kwargs.get("payload", {})
        query = payload.get("query", "")
        create = query.lstrip().startswith("mutation") and "createPost" in query
        if not create:
            return super().json(url, **kwargs)
        count = self.result["create_requests_this_execution"]
        if count:
            if count != 1 or self._correction != (url, kwargs):
                raise ValueError("One-news-post create limit reached")
            self._correction = None
            self.result["create_requests_this_execution"] += 1
            self.result["maximum_create_requests"] = 2
            return self.http.json(url, **kwargs)
        response = super().json(url, **kwargs)
        data = response[0] if isinstance(response, tuple) and response else None
        result = data.get("data", {}).get("createPost") if isinstance(data, dict) and isinstance(data.get("data"), dict) else None
        variables = payload.get("variables")
        post_input = variables.get("input") if isinstance(variables, dict) else None
        if (isinstance(post_input, dict) and post_input.get("assets")
                and isinstance(data, dict) and not data.get("errors")
                and media_input_rejected(result)):
            corrected = copy.deepcopy(kwargs)
            corrected["payload"]["variables"]["input"]["assets"] = []
            self._correction = (url, corrected)
        return response


def validated_snapshot(snapshot, channel):
    for item in snapshot["posts"]:
        if (not isinstance(item, dict) or item.get("channelId") != channel
                or not isinstance(item.get("text"), str) or not isinstance(item.get("id"), str)):
            raise PublicationBlocked("remote_history_inconsistent")
        if item.get("status") in ("scheduled", "sending") and not parse_date(item.get("dueAt")):
            raise PublicationBlocked("remote_schedule_inconsistent")
        if item.get("status") == "sent" and not parse_date(item.get("sentAt")):
            raise PublicationBlocked("remote_schedule_inconsistent")
    return snapshot


def choose_due(api, snapshot, cfg, clock, *, receipt=None):
    channel = snapshot["channel"]
    if channel["timezone"] != cfg["schedule"]["timezone"]:
        raise PublicationBlocked("timezone_mismatch")
    if channel["isQueuePaused"]:
        raise PublicationBlocked("queue_paused")
    if len(snapshot["queue"]) >= cfg["buffer"]["queue_capacity"]:
        raise QueueFull()
    existing = [p.get("sentAt") if p.get("status") == "sent" else p.get("dueAt")
                for p in snapshot["posts"] if p.get("status") in ("scheduled", "sending", "sent")]
    tz = ZoneInfo(cfg["schedule"]["timezone"])
    counts = {}
    for value in existing:
        if date := parse_date(value):
            day = str(date.astimezone(tz).date())
            counts[day] = counts.get(day, 0) + 1
    checked = {}
    for due in slots_between(clock(), cfg, existing):
        day = str(due.astimezone(tz).date())
        if counts.get(day, 0) >= cfg["schedule"]["daily_target"]:
            continue
        if receipt:
            try:
                validate_approval(receipt, cfg, clock(), due=due)
            except ApprovalError as error:
                if error.reason == "sources_expired_or_excluded":
                    continue
                raise
        if day not in checked:
            start = due.astimezone(tz).replace(hour=0, minute=0, second=0, microsecond=0)
            limits = api.daily_limits(start, clock())
            if type(limits.get("isAtLimit")) is not bool:
                raise PublicationBlocked("remote_daily_limit_inconsistent")
            checked[day] = limits["isAtLimit"]
        if not checked[day]:
            return due
    raise PublicationBlocked("no_fresh_available_slot")


def configuration_unchanged(root, cfg):
    path = Path(root) / "config/settings.json"
    if path.is_symlink() or path.parent.is_symlink():
        raise PublicationBlocked("configuration_path_invalid")
    if path.exists() and encoded(load_config(path)) != encoded(cfg):
        raise PublicationBlocked("configuration_changed_during_test")


def duplicate_reason(draft, snapshot):
    cited = {claim["source_id"] for claim in draft["claims"]}
    links = {n["url"] for n in draft["cluster"]["news"] if n["id"] in cited}
    quote_ids = {post_id for url in links if (post_id := x_status_id(url))}
    for post in snapshot["posts"]:
        text = post["text"]
        if post.get("status") not in ("scheduled", "sending", "sent"):
            continue
        if remote_quote_id(post) in quote_ids:
            return "source_already_in_buffer"
        for url in re.findall(r"https://\S+", text):
            if canonical_url(url) in links or x_status_id(url) in quote_ids:
                return "source_already_in_buffer"
        if similarity(draft["body"], re.sub(r"https?://\S+", "", text)) >= 0.78:
            return "text_already_in_buffer"
    return None


def publication_result(text, quote_id):
    result = {"post_text": text}
    if quote_id:
        result.update(quote_id=quote_id, quote_source_url="https://x.com/i/web/status/" + quote_id)
    return result


def run(cfg, root, *, paid=False, publish=False, source_http=None, ai_http=None,
        http=None, clock=now_utc, progress=None):
    root = Path(root)
    result = {**base_result(), "news_test_version": "1.0.0", "paid_mode": paid,
              "publish_mode": publish, "maximum_new_news_posts_per_channel": 1,
              "ai_cost_or_reserved_upper_bound_usd": 0, "content_approval_verified": False,
              "message": "准备单条真实新闻联调；全天自动发布保持关闭。"}
    db, row, mutation_started = None, None, False
    stage = "credential_read"
    try:
        key, organization, channel = local_credentials(root / ".env")
        directory = root / "reports"
        if directory.is_symlink():
            raise ValueError("Linked reports directory")
        directory.mkdir(exist_ok=True)
        with local_file_lock(directory / "buffer-live-test.lock") as acquired:
            if not acquired:
                raise BudgetExceeded("lock")
            stage = "network_route"
            transport = http if http is not None else buffer_http()
            result["route"] = buffer_route_info(transport)
            db = open_ledger(root)
            db.execute("""CREATE TABLE IF NOT EXISTS news_live_approvals (
                test_key TEXT PRIMARY KEY, signature TEXT NOT NULL, updated_at TEXT NOT NULL)""")
            counted = _NewsCountedHTTP(transport, result)
            api = Buffer(key, organization, channel, counted, db, cfg, clock=clock,
                         media_fallback_guard=counted.assert_media_fallback_allowed)
            test_key = digest("audited-news-live-test-v1:" + organization + ":" + channel)
            row = db.one("SELECT * FROM buffer_connectivity_tests WHERE test_key=?", (test_key,))
            stage = "channel_verification"
            if progress:
                progress("读取Buffer目标X频道、队列与当前额度…")
            api.channel_info(clock())
            result.update(buffer_authenticated=True, channel_id=channel)
            # Existing/uncertain submissions are reconciled before RSS or any AI key access.
            if row and row["buffer_post_id"]:
                stage = "post_status"
                if progress:
                    progress("查询已提交的新闻测试帖；不再收集、生成或创建。")
                record_remote(db, row, api.get_post(row["buffer_post_id"], clock()), result, clock())
                result.update(publication_result(row["text"], row.get("quote_id")))
                return result
            since = parse_date(row["created_at"]) - timedelta(minutes=2) if row else clock() - timedelta(hours=max(24, cfg["collection"]["max_age_hours"]))
            stage = "queue_snapshot"
            snapshot = validated_snapshot(api.snapshot(clock(), since), channel)
            if row and row["status"] == "sending":
                matches = [p for p in snapshot["posts"] if same_post(row, p)]
                if len(matches) == 1:
                    record_remote(db, row, matches[0], result, clock())
                    result.update(reconciled_without_resend=True,
                                  **publication_result(row["text"], row.get("quote_id")))
                else:
                    result.update(status="delivery_unconfirmed", candidate_matches=len(matches),
                                  message="旧新闻提交未唯一确认。保留账本；只核对，不再次创建。")
                return result
            if row and row["status"] not in ("rejected", "budget_blocked"):
                raise AmbiguousDelivery()
            stage = "publication_preflight"
            configuration_unchanged(root, cfg)
            choose_due(api, snapshot, cfg, clock)
            stage = "private_approval"
            cached = db.one("SELECT signature FROM news_live_approvals WHERE test_key=?", (test_key,))
            try:
                receipt, draft = load_approval(root, cfg, clock(), signature=cached["signature"] if cached else None)
            except ApprovalError as error:
                recoverable = ("no_approved_news", "missing_private_ledger", "sources_expired_or_excluded",
                               "editorial_or_sources_changed")
                if error.reason not in recoverable or (cached and error.reason in ("no_approved_news", "missing_private_ledger")):
                    raise
                stage = "news_preview"
                preview = run_preview(cfg, root, paid=paid, source_http=source_http,
                                      ai_http=ai_http, clock=clock, progress=progress)
                result.update(preview=preview, openai_accessed=preview["credentials_read"],
                              ai_billable_calls=preview["billable_requests_attempted"],
                              ai_cost_or_reserved_upper_bound_usd=preview["cost_or_reserved_upper_bound_usd"])
                save_preview_report(root, preview)
                if not paid:
                    result.update(status="preflight_only", message="公开RSS与Buffer只读预检完成，未调用AI或创建帖子。")
                    return result
                if preview["status"] not in ("completed", "already_previewed") or preview["qualified_posts"] != 1:
                    result.update(status="news_not_approved", message="新闻未完成全部审核或没有合格内容，未提交。保留原预算和检查点。")
                    return result
                stage = "private_approval"
                receipt, draft = load_approval(root, cfg, clock(), signature=preview["batch_signature"])
            if progress:
                progress("独立审核凭据已核验，复查最新队列、重复内容和排期时效…")
            result.update(content_approval_verified=True, approval_signature=receipt["signature"],
                          topic_id=draft["cluster"]["topic_id"], quality_score=receipt["review"]["quality_score"])
            db.execute("INSERT INTO news_live_approvals VALUES(?,?,?) ON CONFLICT(test_key) DO UPDATE SET signature=excluded.signature,updated_at=excluded.updated_at",
                       (test_key, receipt["signature"], iso(clock())))
            stage = "queue_refresh"
            snapshot = validated_snapshot(api.snapshot(clock(), clock() - timedelta(hours=max(24, cfg["collection"]["max_age_hours"]))), channel)
            if reason := duplicate_reason(draft, snapshot):
                raise PublicationBlocked(reason)
            due = choose_due(api, snapshot, cfg, clock, receipt=receipt)
            # Re-read the receipt and confirmed usage immediately before a public side effect.
            stage = "final_approval"
            receipt, draft = load_approval(root, cfg, clock(), signature=receipt["signature"], due=due)
            # Derive optional attachments only from the freshly verified private
            # receipt, never from editable/public preview JSON or a new fetch.
            cited = {claim["source_id"] for claim in draft["claims"]}
            media = select_post_media([source for source in draft["cluster"]["news"]
                                       if source["id"] in cited], cfg)
            submission = pin_publication({"text": draft["text"], "evidence_json": json.dumps({
                "approval_signature": receipt["signature"], "policy_hash": receipt["policy_hash"],
                "news": draft["cluster"]["news"], "claims": draft["claims"], "media": media,
            }, ensure_ascii=False, sort_keys=True)})
            publication = publication_for(submission)
            if media and not publication["quote_id"]:
                result["maximum_create_requests"] = 2
                result["media"] = [{key: item[key] for key in ("type", "url", "source_url")} for item in media]
            result.update(**publication_result(publication["text"], publication["quote_id"]),
                          scheduled_at_utc=iso(due),
                          scheduled_at_local=due.astimezone(ZoneInfo(cfg["schedule"]["timezone"])).isoformat())
            if not publish:
                result.update(status="approved_preview_only", message="真实新闻已通过独立审核；本次没有创建帖子。")
                return result
            configuration_unchanged(root, cfg)
            if local_credentials(root / ".env") != (key, organization, channel):
                raise PublicationBlocked("credentials_changed_during_test")
            if due <= clock():
                raise PublicationBlocked("schedule_already_passed")
            if progress:
                details = "\n引用原帖：" + result["quote_source_url"] if publication["quote_id"] else ""
                progress("即将提交1条审核通过的新闻，Buffer计划时间：" + result["scheduled_at_local"]
                         + "\n" + publication["text"] + details)
            now = clock()
            db.execute("""INSERT INTO buffer_connectivity_tests
                (test_key,organization_id,channel_id,text,quote_id,due_at,status,created_at,updated_at)
                VALUES(?,?,?,?,?,?,'sending',?,?) ON CONFLICT(test_key) DO UPDATE SET
                text=excluded.text,quote_id=excluded.quote_id,due_at=excluded.due_at,status='sending',
                created_at=excluded.created_at,updated_at=excluded.updated_at""",
                       (test_key, organization, channel, publication["text"], publication["quote_id"],
                        iso(due), iso(now), iso(now)))
            row = db.one("SELECT * FROM buffer_connectivity_tests WHERE test_key=?", (test_key,))
            stage, mutation_started = "create_news_post", True
            post = api.create(submission, due, clock())
            if post.get("_media_delivery") in ("attached", "text_fallback"):
                result["media_delivery"] = {"status": post["_media_delivery"]}
                if post["_media_delivery"] == "text_fallback":
                    result["media_delivery"]["reason"] = "media_rejected"
            record_remote(db, row, post, result, clock())
    except (QueueFull, DefinitiveRejection) as error:
        if db and row and mutation_started:
            db.execute("UPDATE buffer_connectivity_tests SET status='rejected',updated_at=? WHERE test_key=?", (iso(clock()), row["test_key"]))
        result.update(status="queue_or_daily_limit" if isinstance(error, QueueFull) else "definitively_rejected",
                      message="Buffer队列/额度或明确拒绝，未自动重试。")
    except BudgetExceeded as error:
        if db and row and mutation_started:
            db.execute("UPDATE buffer_connectivity_tests SET status='budget_blocked',updated_at=? WHERE test_key=?", (iso(clock()), row["test_key"]))
        result.update(status="request_budget_or_lock_blocked", error_code=error.reason,
                      message="请求预算、冷却或并发锁阻止，已停止。")
    except AmbiguousDelivery:
        result.update(status="delivery_unconfirmed", message="新闻提交结果未确认。保留账本；重复运行只核对，不重发。")
    except (ApprovalError, PublicationBlocked) as error:
        result.update(status="approval_or_preflight_blocked", error_code=error.reason, failure_stage=stage,
                      message="审核凭据、来源时效、重复检查或排期条件未通过，未创建。")
    except (CredentialsError, RemoteError, OSError, sqlite3.DatabaseError, ValueError,
            KeyError, TypeError, AttributeError) as error:
        if mutation_started:
            result.update(status="delivery_unconfirmed", failure_stage=stage,
                          message="提交或落盘未确认。保留账本；下次只核对，不再次创建。")
        else:
            fail(result, error, stage)
    finally:
        if db:
            db.close()
        result["finished_at_utc"] = iso(clock())
    return result


def save_report(root, result):
    root = Path(root)
    if (root / "reports").is_symlink():
        raise ValueError("Linked report destination")
    atomic_write(root / "reports/news-live-test.json", json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    text = "单条真实新闻联调\n状态：" + result["status"] + "\n" + result.get("message", "")
    text += "\n本次AI计费/预留：$" + str(result["ai_cost_or_reserved_upper_bound_usd"])
    text += "\n本次创建请求：" + str(result["create_requests_this_execution"])
    if preview := result.get("preview"):
        text += "\n新闻预览状态：" + preview["status"]
        text += "\n" + preview.get("message", "") + "\n" + collection_summary(preview)
        text += "\n未确认AI请求：" + str(preview["unresolved_request_count"])
        if preview.get("failure_stage"):
            text += "\n新闻停止阶段：" + preview["failure_stage"]
        if preview.get("saved_next_stage"):
            text += "\n已保存检查点，下次缺少阶段：" + preview["saved_next_stage"]
        text += "\n该新闻批次累计AI费用：$" + str(preview["batch_cost_total_usd"])
    if result.get("error_code"):
        text += "\n停止原因：" + result["error_code"]
    if result.get("scheduled_at_local"):
        text += "\nBuffer计划时间：" + result["scheduled_at_local"]
    if result.get("media_delivery", {}).get("status") == "attached":
        text += "\n来源素材已附加。"
    elif result.get("media_delivery", {}).get("status") == "text_fallback":
        text += "\n来源素材未能附上；已保留正文和原始来源链接。"
    if result.get("post_text"):
        text += "\n\n" + result["post_text"]
    if result.get("quote_source_url"):
        text += "\n引用原帖：" + result["quote_source_url"]
    if result.get("buffer_post_id"):
        text += "\n\nBuffer ID：" + result["buffer_post_id"]
    atomic_write(root / "reports/news-live-test.txt", text + "\n")
