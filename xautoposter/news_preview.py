"""Bounded real-source AI previews with an isolated, durable local test ledger.

No publisher, production database URL, account credentials, or deployment code is imported.
Default collection-only mode never reads the OpenAI key. Paid mode shares the
existing fictional benchmark's budget, lock and unresolved-request protection.
"""

import copy
import json
import math
import os
import re
import sqlite3
from collections import Counter
from dataclasses import asdict
from datetime import timedelta
from pathlib import Path

from .ai import BudgetExceeded, COMPOSE, ContentResponseError, OpenAI, RANK, balanced_candidates, fit_rank_candidates, validate_schema
from .ai_connection import CredentialsError, apply_failure, read_key, verify_model
from .collectors import Collector, News
from .content_categories import CONTENT_TYPES
from .content_strategy import WRITING_VERSION
from .cost_testing import LimitedLedger, MeteredHTTP, RUN_CAP
from .database import Database
from .editorial import POLICY_VERSION, news_blocked
from .local_proxy import openai_http, route_info
from .media import normalize_media, select_post_media
from .news_approval import _legacy_content_schema, initialize as initialize_approvals, store as store_approval
from .quality import draft_check, eligible_clusters, review_passes
from .security import atomic_write, local_file_lock, public_url, sensitive
from .transport import HTTP, RemoteError
from .util import clean_text, digest, iso, normalize, now_utc, parse_date
from .x_policy import effective_policy_config
from .x_trends import report_to_news

DAILY_CAP = 0.10
MONTHLY_CAP = 0.30
MAX_POSTS = 1


def collection_config(cfg):
    result = copy.deepcopy(cfg)
    result["sources"] = [s for s in result["sources"]
                         if s.get("enabled") and s["kind"] in ("rss", "json") and not s.get("token_env")]
    return result


def curated_preview_sources(cfg, curated, now):
    """Validate internal operator-selected original context; never fetch manual URLs."""
    if not isinstance(curated, (tuple, list)) or len(curated) > 10:
        raise ValueError("人工原始材料必须为最多10项的列表。")
    result, news = copy.deepcopy(cfg), []
    ids = {source["id"] for source in cfg["sources"]}
    source_fields = {"id", "kind", "enabled", "url", "allowed_domains", "publisher", "trust", "primary", "note"}
    item_fields = {"title", "url", "summary", "published_at"}
    for entry in curated:
        if not isinstance(entry, dict) or set(entry) != {"source", "item"}:
            raise ValueError("人工原始材料结构无效。")
        source, item = entry["source"], entry["item"]
        if (not isinstance(source, dict) or set(source) != source_fields
                or not isinstance(item, dict) or set(item) != item_fields
                or sensitive(entry)):
            raise ValueError("人工原始材料字段无效或包含敏感信息。")
        sid, trust = source["id"], source["trust"]
        if (not isinstance(sid, str) or not re.fullmatch(r"manual-[a-z0-9][a-z0-9-]{0,73}", sid)
                or sid in ids or source["kind"] != "manual" or source["enabled"] is not True
                or source["primary"] is not True or type(trust) not in (int, float)
                or not math.isfinite(trust) or not .8 <= trust <= .95
                or not isinstance(source["publisher"], str) or not 1 <= len(source["publisher"]) <= 300
                or not isinstance(source["note"], str) or not 1 <= len(source["note"]) <= 4000
                or not isinstance(source["allowed_domains"], list) or not 1 <= len(source["allowed_domains"]) <= 10
                or any(not isinstance(d, str) or not d for d in source["allowed_domains"])
                or source["url"] != item["url"]
                or any(not isinstance(v, str) or not v for v in item.values())
                or len(item["title"]) > 4000 or len(item["summary"]) > 30000):
            raise ValueError("人工原始材料元数据无效。")
        public_url(source["url"], source["allowed_domains"], resolve=False)
        converted = Collector(None, result).convert(source, item, now)
        if converted is None:
            raise ValueError("人工原始材料未通过时效、政治或事实来源初筛。")
        # Operator originals and imported X samples retain their complete text;
        # the existing model input bound can fit fewer sources without truncation.
        converted.summary = clean_text(item["summary"])
        ids.add(sid)
        result["sources"].append(copy.deepcopy(source))
        news.append(asdict(converted))
    return result, news


def source_signature(news, cfg, *, max_posts=MAX_POSTS):
    """Stable evidence/policy identity, including the legacy single-post receipt."""
    cfg = effective_policy_config(cfg)
    policy = {k: cfg[k] for k in ("editorial", "collection", "sources")}
    data = {"policy_version": POLICY_VERSION, "policy": policy,
            "news": sorted(news, key=lambda item: item["id"])}
    if max_posts != MAX_POSTS:
        data["maximum_preview_posts"] = max_posts
    return digest(json.dumps(data, sort_keys=True, ensure_ascii=False))


def news_signature(news, cfg, *, max_posts=MAX_POSTS):
    """Separate unfinished or completed previews made with different writers."""
    return WRITING_VERSION + ":" + source_signature(news, cfg, max_posts=max_posts)


def approval_signature_matches(signature, news, cfg):
    """A writing upgrade does not revoke an already audited source receipt.

    The prefix records how a preview was generated; it grants no publishing
    permission. Receipt integrity, audit usage and every factual/policy check
    still belong to news_approval.validate/load.
    """
    if not isinstance(signature, str):
        return False
    match = re.fullmatch(r"(?:[a-z][a-z0-9-]{0,63}:)?([a-f0-9]{64})", signature)
    return bool(match and match[1] == source_signature(news, cfg))


def tracked_preview_sources(report, cfg, now, limit=10):
    """Validate a saved X snapshot and keep its observations separate from original words.

    Internal input only: the console reads one fixed local artifact. This pure
    adapter never reads credentials or a database and never calls the X API.
    """
    if type(limit) is not int or not 0 <= limit <= 10:
        raise ValueError("Invalid tracked preview source limit")
    if isinstance(report, dict) and report.get("version") == 2 and report.get("manual_preview") is True:
        from .x_reader_preview import manual_preview_sources
        return manual_preview_sources(report, cfg, now, limit)
    if report is None or limit == 0 or not cfg.get("x_tracking", {}).get("enabled"):
        return [], {}
    news, contexts = report_to_news(report, cfg, now)
    sources, sampling_context = [], {}
    for row in news[:limit]:
        observed = contexts[row["id"]]
        source = {
            "id": "manual-x-" + row["url"].rsplit("/", 1)[-1], "kind": "manual",
            "enabled": True, "url": row["url"], "allowed_domains": ["x.com"],
            "publisher": row["publisher"], "trust": row["trust"], "primary": True,
            "note": observed["scope_notice"] + " " + observed["evidence_scope"],
        }
        if any(existing["id"] == source["id"] for existing in cfg["sources"]):
            continue
        sources.append({"source": source, "item": {
            "title": row["title"], "url": row["url"], "summary": row["summary"],
            "published_at": row["published_at"],
        }})
        sampling_context[row["id"]] = {
            key: copy.deepcopy(value) for key, value in observed.items() if key != "full_text"
        }
    return sources, sampling_context


def usable_news(items, cfg, now, *, counts=None, priority_ids=None):
    """Recheck age/policy and exact duplicates before any credential access or AI."""
    ids, titles, output = set(), set(), []
    counts = counts if counts is not None else Counter()
    for item in sorted(items, key=lambda n: (n["trust"], n["published_at"]), reverse=True):
        date = parse_date(item.get("published_at"))
        if (not date or not now - timedelta(hours=cfg["collection"]["max_age_hours"]) <= date
                <= now + timedelta(minutes=cfg["collection"]["future_tolerance_minutes"])):
            counts["date_outside_window"] += 1
            continue
        if news_blocked(item, cfg):
            counts["political_or_operator_excluded"] += 1
            continue
        if item["trust"] < cfg["editorial"]["min_trust"]:
            counts["below_minimum_trust"] += 1
            continue
        if item["id"] in ids or item["title_hash"] in titles:
            counts["duplicate_url_or_title"] += 1
            continue
        ids.add(item["id"])
        titles.add(item["title_hash"])
        output.append(item)
    priorities = set(priority_ids or ())
    output.sort(key=lambda n: n["published_at"], reverse=True)
    originals = [n for n in output if n["id"] in priorities]
    originals.sort(key=lambda n: (n.get("x_context", {}).get("watched_author", False),
                                   n.get("x_context", {}).get("score", 0)), reverse=True)
    output = balanced_candidates(originals, [n for n in output if n["id"] not in priorities],
                                 min_trust=cfg["editorial"]["min_trust"])
    counts["candidate_limit"] += max(0, len(output) - cfg["collection"]["max_candidates"])
    return output[:cfg["collection"]["max_candidates"]]


def initialize_preview_table(db):
    db.execute("""CREATE TABLE IF NOT EXISTS preview_batches (
        signature TEXT PRIMARY KEY, started_at TEXT NOT NULL, status TEXT NOT NULL,
        report_json TEXT NOT NULL DEFAULT '{}', checkpoint_json TEXT NOT NULL DEFAULT '{}')""")
    if "checkpoint_json" not in {r["name"] for r in db.rows("PRAGMA table_info(preview_batches)")}:
        db.execute("ALTER TABLE preview_batches ADD COLUMN checkpoint_json TEXT NOT NULL DEFAULT '{}'")
    db.execute("""CREATE TABLE IF NOT EXISTS preview_legacy_reports (
        signature TEXT PRIMARY KEY, archived_at TEXT NOT NULL, report_json TEXT NOT NULL)""")
    initialize_approvals(db)


def preview_history(db, cfg, now):
    rows = db.rows("SELECT report_json FROM preview_batches WHERE started_at>=? "
                   "AND status='completed' ORDER BY started_at DESC LIMIT 64",
                   (iso(now - timedelta(days=cfg["retention"]["dedup_days"])),))
    history = []
    for row in rows:
        for post in json.loads(row["report_json"]).get("preview_posts", []):
            history.append({"topic_id": post["topic_id"], "topic_label": post.get("topic", ""),
                            "text": post["text"]})
    return history[:24]


def validate_checkpoint(state, *, max_posts=MAX_POSTS):
    if state.get("next_stage") not in ("compose", "audit"):
        raise ValueError("Invalid checkpoint stage")
    try:
        if (type(state.get("maximum_preview_posts", 1)) is not int
                or state.get("maximum_preview_posts", 1) != max_posts
                or not 1 <= len(state["selected"]) <= max_posts):
            raise ValueError("Invalid checkpoint preview limit")
        rank_schema = RANK["properties"]["clusters"]["items"]
        compose_schema = COMPOSE["properties"]["posts"]["items"]
        legacy = all("content_type" not in cluster for cluster in state["selected"])
        if state["next_stage"] == "audit":
            legacy = legacy and all("content_type" not in draft for draft in state["valid"])
        if legacy:
            rank_schema = _legacy_content_schema(rank_schema)
            compose_schema = _legacy_content_schema(compose_schema)
        for cluster in state["selected"]:
            if set(cluster) != set(rank_schema["required"]) | {"news", "topic_id"}:
                raise ValueError("Invalid checkpoint cluster")
            validate_schema({k: cluster[k] for k in rank_schema["required"]}, rank_schema)
        if state["next_stage"] == "audit":
            if not 1 <= len(state["valid"]) <= max_posts:
                raise ValueError("Invalid checkpoint preview count")
            for draft in state["valid"]:
                if set(draft) != set(compose_schema["required"]) | {"text", "cluster"}:
                    raise ValueError("Invalid checkpoint draft")
                validate_schema({k: draft[k] for k in compose_schema["required"]}, compose_schema)
    except (KeyError, TypeError):
        raise ValueError("Invalid checkpoint content") from None


def run_preview(cfg, root, *, paid=False, source_http=None, ai_http=None,
                clock=now_utc, progress=None, restart_confirmed_legacy=False, max_posts=MAX_POSTS,
                curated_sources=(), tracking_report=None):
    if type(max_posts) is not int or not 1 <= max_posts <= 5:
        raise ValueError("预览数量必须为1到5之间的整数。")
    max_posts = min(max_posts, cfg["schedule"]["max_per_run"])
    if cfg["ai"]["model"] != "gpt-6.1-sol":
        raise ValueError("本工具仅核实 gpt-6.1-sol；不会更换模型。")
    cfg, curated_news = curated_preview_sources(cfg, curated_sources, clock())
    tracked_sources, tracked_context = tracked_preview_sources(
        tracking_report, cfg, clock(), max(0, 10 - len(curated_news)))
    for entry in tracked_sources:
        source, item = entry["source"], entry["item"]
        cfg["sources"].append(source)
        # Already validated as complete literal X text by report_to_news. Do not
        # run an HTML parser or shorten it: sampling metadata stays in x_context.
        row = asdict(News(digest(item["url"]), source["id"], item["url"], item["title"],
                          item["summary"], item["published_at"], source["trust"], 1,
                          source["publisher"], digest(normalize(item["title"]))))
        row["x_context"] = tracked_context[row["id"]]
        curated_news.append(row)
    root = Path(root)
    budget_limits_enabled = cfg["ai"].get("budget_limits_enabled", True) is not False
    result = {"preview_version": "1.3.0", "status": "not_started", "paid_mode": paid,
              "budget_limits_enabled": budget_limits_enabled,
              "model": cfg["ai"]["model"], "synthetic_material_only": False,
              "public_posts_created": 0, "buffer_accessed": False,
              "production_database_accessed": False, "config_changed": False,
              "credentials_written": False, "credentials_read": False,
              "maximum_billable_calls": 3 if paid else 0, "maximum_preview_posts": max_posts,
              "daily_shared_test_cap_usd": min(DAILY_CAP, cfg["ai"]["daily_budget_usd"]) if budget_limits_enabled else None,
              "monthly_shared_test_cap_usd": min(MONTHLY_CAP, cfg["ai"]["monthly_budget_usd"]) if budget_limits_enabled else None,
              "single_test_cap_usd": RUN_CAP if budget_limits_enabled else None,
              "max_age_hours": cfg["collection"]["max_age_hours"],
              "eligible_news_items": 0, "qualified_posts": 0, "preview_posts": [], "stages": [],
              "curated_sources_used": len(curated_news),
              "monthly_estimate_status": "insufficient_single_topic_sample",
              "note": "真实公开 RSS/JSON 来源的隔离预览；不代表 X 热度。审核只核对所附摘录，不能保证现实事实。"
                      "测试与旧模拟计费测试共用持久账本；金额限制开关遵循项目配置。"}
    if tracked_sources:
        result["note"] = ("真实公开 RSS/JSON 与已验证 X 观察池采样的隔离预览；采样只代表观察池关注度，"
                          "不代表 X 全站热榜或作者观点的事实核验。完整原文与互动记录分开提供。"
                          "测试费用继续使用原持久账本；金额限制开关遵循项目配置。")
    test_cfg = copy.deepcopy(cfg)
    if budget_limits_enabled:
        test_cfg["ai"].update(daily_budget_usd=result["daily_shared_test_cap_usd"],
                              monthly_budget_usd=result["monthly_shared_test_cap_usd"])
        for name, limit in {"rank": 800, "compose": 1200, "audit": 800}.items():
            test_cfg["ai"].setdefault("stage_output_tokens", {})[name] = min(
                limit, cfg["ai"].get("stage_output_tokens", {}).get(name, cfg["ai"]["max_output_tokens"]))
    db, metered, signature, checkpoint, client = None, None, None, False, None
    saved_state, prior_cost, previous, old, recent = {}, 0, None, {}, None
    issued, rejected = set(), Counter()
    stage = "local_ledger"
    try:
        directory = root / "reports"
        if directory.is_symlink():
            raise ValueError("Refusing linked reports directory")
        directory.mkdir(exist_ok=True)
        with local_file_lock(directory / "ai-cost-tests.lock") as acquired:
            if not acquired:
                raise BudgetExceeded("lock")
            if paid:
                ledger = directory / "ai-cost-tests.db"
                if ledger.is_symlink():
                    raise ValueError("Refusing linked test ledger")
                if not ledger.exists():
                    atomic_write(ledger, "")
                if os.name != "nt" and ledger.stat().st_mode & 0o077:
                    raise ValueError("Test ledger permissions too broad")
                db = Database("sqlite:///" + str(ledger), initialize=True)
                initialize_preview_table(db)
                pending = db.rows("SELECT id FROM api_usage WHERE provider='openai' AND result='reserved'")
                if pending:
                    result.update(status="unresolved_previous_test", prior_unresolved_request_count=len(pending),
                                  message="之前请求可能已计费，先核对 Platform 用量；不会重发，请保留账本。")
                    return result
                if db.one("SELECT signature FROM preview_batches WHERE status='in_progress' LIMIT 1"):
                    result.update(status="previous_preview_incomplete",
                                  message="之前预览未完整记录，已停止；保留账本，先核对旧报告与用量。")
                    return result
            stage = "source_collection"
            if progress:
                progress("读取公开 RSS/JSON 来源，按原时效和政治排除规则筛选…")
            source_cfg = collection_config(cfg)
            transport = source_http if source_http is not None else HTTP(timeout=12)
            collector = Collector(transport, source_cfg)
            now = clock()
            items = collector.collect(now) + curated_news
            candidate_counts = Counter()
            news = usable_news(items, cfg, clock(), counts=candidate_counts,
                               priority_ids={item["id"] for item in curated_news})
            if any("x_context" in row for row in news):
                recent = preview_history(db, cfg, clock()) if paid else []
                fitted = fit_rank_candidates(test_cfg, news, recent, cfg["collection"]["max_candidates"], now)
                candidate_counts["model_input_bound"] += len(news) - len(fitted)
                news = fitted
            result.update(enabled_public_rss_sources=sum(s["kind"] == "rss" for s in source_cfg["sources"]),
                          enabled_public_json_sources=sum(s["kind"] == "json" for s in source_cfg["sources"]),
                          enabled_public_sources=len(source_cfg["sources"]),
                          skipped_other_or_authenticated_sources=sum(
                              s.get("enabled", False) and s["kind"] != "manual" and s not in source_cfg["sources"]
                              for s in cfg["sources"]),
                          source_errors=collector.errors, source_diagnostics=collector.diagnostics,
                          post_collection_filter_counts={k: v for k, v in sorted(candidate_counts.items()) if v},
                          collection_outcome=("candidates_available" if news else
                              "no_enabled_public_sources" if not source_cfg["sources"] else
                              "all_sources_unavailable" if all(r["status"] == "unavailable" for r in collector.diagnostics) else
                              "post_collection_filtered" if items else "no_eligible_items"),
                          collected_news_items=len(items),
                          eligible_news_items=len(news), news_sources=[{
                              "id": n["id"], "source": n["source_id"], "title": n["title"],
                              "url": n["url"], "published_at": n["published_at"]} for n in news])
            if not news:
                message = {
                    "all_sources_unavailable": "全部公开来源读取失败；查看逐源原因，未调用AI。",
                    "no_enabled_public_sources": "没有启用公开来源；未读取AI密钥、未调用AI。",
                    "post_collection_filtered": "采集素材未通过时效、政治、可靠性或去重复查；未调用AI。",
                }.get(result["collection_outcome"], "没有合格的新素材；逐源报告显示过期、缺日期/摘要等筛选数量。未调用AI。")
                result.update(status="no_recent_news", message=message)
                return result
            if not paid:
                result.update(status="collection_only", message="仅检查真实素材；没有读取密钥、调用 AI 或生成帖子。")
                return result
            signature = news_signature(news, cfg, max_posts=max_posts)
            result["batch_signature"] = signature
            previous = db.one("SELECT * FROM preview_batches WHERE signature=?", (signature,))
            if previous:
                old = json.loads(previous["report_json"])
                saved_state = json.loads(previous["checkpoint_json"])
                if old.get("maximum_preview_posts", 1) != max_posts:
                    raise ValueError("Saved preview limit mismatch")
                resumable = (previous["status"] == "budget_or_lock_blocked"
                             and saved_state.get("next_stage") in ("compose", "audit")
                             and old.get("unresolved_request_count") == 0)
                legacy = (previous["status"] == "budget_or_lock_blocked"
                          and old.get("preview_version") == "1.0.0" and not saved_state
                          and old.get("unresolved_request_count") == 0)
                if legacy and not restart_confirmed_legacy:
                    result.update(status="legacy_preview_incomplete", message=
                        "旧版未保存未审核草稿，不能仅补审核。默认不重复生成；需明确选择一次旧版重测。")
                    return result
                if resumable or legacy:
                    if resumable:
                        validate_checkpoint(saved_state, max_posts=max_posts)
                    prior_cost = old.get("batch_cost_total_usd", old.get("cost_or_reserved_upper_bound_usd", 0))
                    result.update(batch_cost_before_this_execution_usd=prior_cost,
                                  resumed_from_stage=saved_state.get("next_stage"),
                                  legacy_restart=legacy)
                    if resumable:
                        result["maximum_billable_calls"] = 1 if saved_state["next_stage"] == "audit" else 2
                else:
                    result.update(status="already_previewed", qualified_posts=old.get("qualified_posts", 0),
                                  preview_posts=old.get("preview_posts", []),
                                  previous_batch_status=old.get("status"),
                                  previous_batch_cost_usd=old.get("batch_cost_total_usd", old.get("cost_or_reserved_upper_bound_usd")),
                                  message="相同素材与配置已测试；返回旧预览，本次没有 AI 调用或新增计费。")
                    return result
            if recent is None:
                recent = preview_history(db, cfg, clock())
            result["recent_preview_history_items"] = len(recent)
            stage = "credential_read"
            key, _ = read_key(root / ".env")
            result["credentials_read"] = True
            stage = "network_settings"
            http = ai_http if ai_http is not None else openai_http(timeout=120)
            result["route"] = route_info(http)
            metered = MeteredHTTP(http, cfg["ai"]["model"])
            stage = "model_verification"
            verify_model(key, cfg, metered)
            result["authentication_verified"] = True
            batch_started = parse_date(previous["started_at"]) if previous else clock()
            if not batch_started:
                raise ValueError("Invalid checkpoint date")
            client = OpenAI(key, metered, LimitedLedger(db, batch_started, issued,
                            budget_limits_enabled=budget_limits_enabled), test_cfg, clock=clock,
                            output_floors={"rank": 256, "compose": 512, "audit": 256})
            if previous:
                if result.get("legacy_restart"):
                    db.execute("INSERT INTO preview_legacy_reports(signature,archived_at,report_json) "
                               "VALUES(?,?,?) ON CONFLICT DO NOTHING", (signature, iso(clock()), previous["report_json"]))
                db.execute("UPDATE preview_batches SET status='in_progress' WHERE signature=?", (signature,))
            else:
                db.execute("INSERT INTO preview_batches(signature,started_at,status) VALUES(?,?,'in_progress')",
                           (signature, iso(batch_started)))
            checkpoint = True
            if saved_state:
                ranked = saved_state["selected"]
            else:
                stage = "rank"
                metered.stage = stage
                if progress:
                    progress(f"AI 筛选真实选题，最多{max_posts}条：最多一次请求，不自动重试…")
                ranked = client.rank(news, recent, clock())
            rank_rejections = Counter()
            selected = eligible_clusters(ranked, news, test_cfg, recent,
                on_reject=lambda code, ids: rank_rejections.update([code]))[:max_posts]
            result["rank_best_value_score"] = max((c["value_score"] for c in ranked), default=None)
            result["ranking_rejection_reasons"] = dict(rank_rejections)
            result["ranking_assessments"] = [{k: c[k] for k in
                ("news_ids", "value_score", "relevant", "timely", "reliable", "assessment_reason")
                if k in c} for c in ranked]
            result["selected_topics"] = len(selected)
            if not selected:
                result.update(status="no_selected_topics", message="AI 未选出有价值且证据可靠的选题，停止后续调用。")
                return result
            if not saved_state:
                saved_state = {"next_stage": "compose", "selected": selected,
                               "maximum_preview_posts": max_posts}
                db.execute("UPDATE preview_batches SET checkpoint_json=? WHERE signature=?",
                           (json.dumps(saved_state, ensure_ascii=False), signature))
            if saved_state["next_stage"] == "audit":
                drafts = saved_state["valid"]
            else:
                stage = "compose"
                metered.stage = stage
                if progress:
                    progress(f"AI 撰写最多{max_posts}条真实草稿：最多一次请求…")
                drafts = client.compose(selected, clock(), recent)
            index, seen, valid = {c["key"]: c for c in selected}, set(), []
            for draft in drafts:
                if draft["key"] in seen or draft["key"] not in index:
                    rejected["duplicate_or_unknown_topic"] += 1
                    continue
                seen.add(draft["key"])
                cluster = index[draft["key"]]
                selected_type = cluster.get("content_type")
                if ("content_type" in cluster and selected_type not in CONTENT_TYPES
                        or "content_type" in draft and draft["content_type"] not in CONTENT_TYPES
                        or selected_type in CONTENT_TYPES and draft.get("content_type") != selected_type):
                    rejected["content_type_mismatch"] += 1
                    continue
                checked, reason = draft_check(draft, cluster, test_cfg,
                                              recent + [{"text": p["text"]} for p in valid])
                if checked:
                    valid.append(checked)
                else:
                    rejected[reason] += 1
            result.update(generated_drafts=len(drafts), locally_valid_drafts=len(valid))
            if not valid:
                result.update(status="no_valid_drafts", message="草稿未通过本地事实、政治、长度或重复检查，停止。")
                return result
            saved_state = {"next_stage": "audit", "selected": selected, "valid": valid,
                           "maximum_preview_posts": max_posts}
            db.execute("UPDATE preview_batches SET checkpoint_json=? WHERE signature=?",
                       (json.dumps(saved_state, ensure_ascii=False), signature))
            stage = "audit"
            metered.stage = stage
            if progress:
                progress(f"AI 独立审核最多{max_posts}条的事实与质量：最多一次请求…")
            reviews, indexed = client.audit(valid, recent, clock()), {}
            for review in reviews:
                indexed[review["key"]] = None if review["key"] in indexed else review
            for draft in valid:
                review = indexed.get(draft["key"])
                if not review_passes(review, test_cfg):
                    rejected["audit_rejected_or_missing"] += 1
                    continue
                if len(usable_news(draft["cluster"]["news"], cfg, clock())) != len(draft["cluster"]["news"]):
                    rejected["source_expired_before_result"] += 1
                    continue
                audits = [r for r in db.rows("SELECT id,stage,result FROM api_usage WHERE provider='openai'")
                          if r["id"] in issued and r["stage"] == "audit"
                          and r["result"] in ("charged", "charged_upper_bound")]
                if len(audits) != 1:
                    raise ValueError("Confirmed audit usage missing")
                # Batch candidates are display-only. A single-post receipt keeps its
                # source digest and writer prefix; prior approved writers remain valid.
                if max_posts == MAX_POSTS and not curated_news:
                    store_approval(db, signature, cfg, news, draft, review, audits[0]["id"], clock())
                preview_post = {"topic_id": draft["cluster"]["topic_id"],
                    "topic": draft["cluster"]["label"], "text": draft["text"],
                    "quality_score": review["quality_score"], "status": "preview_only",
                    "claims": draft["claims"], "source_ids": draft["cluster"]["news_ids"]}
                cited = {claim["source_id"] for claim in draft["claims"]}
                media = select_post_media([item for item in draft["cluster"]["news"] if item["id"] in cited], cfg)
                if media:
                    preview_post["media"] = media
                result["preview_posts"].append(preview_post)
            result.update(status="completed", qualified_posts=len(result["preview_posts"]),
                          message="真实素材预览完成；只保存通过审核的草稿，没有安排或发布任何帖子。")
    except (RemoteError, CredentialsError, OSError, ValueError, sqlite3.DatabaseError) as error:
        apply_failure(result, error, stage, "preview_failed")
    except BudgetExceeded as error:
        result.update(status="budget_or_lock_blocked", failure_stage=stage,
                      budget_block_reason=error.reason, budget_block_details=error.details,
                      message="测试预算、冷却或锁限制；已停止，没有自动加预算或重试。")
    except ContentResponseError:
        result.update(status="response_unconfirmed", failure_stage=stage,
                      message="响应或用量不完整，可能已经计费；停止调用，不自动重试。")
    finally:
        result["stages"] = metered.records if metered else []
        result["request_budgets"] = client.request_budgets if client else []
        rows = []
        if db:
            rows = [r for r in db.rows("SELECT id,effective_usd,result FROM api_usage WHERE provider='openai'")
                    if r["id"] in issued]
        cost = sum(r["effective_usd"] for r in rows)
        result.update(billable_requests_attempted=len(rows),
                      cost_or_reserved_upper_bound_usd=round(cost, 8),
                      batch_cost_total_usd=round(prior_cost + cost, 8),
                      saved_next_stage=saved_state.get("next_stage") if result["status"] == "budget_or_lock_blocked" else None,
                      unresolved_request_count=sum(r["result"] == "reserved" for r in rows),
                      rejected_draft_counts=dict(rejected), finished_at_utc=iso(clock()))
        # Exceptions/interruptions before a final status retain in_progress and stop the next run.
        if db and checkpoint and result["status"] != "not_started":
            if (previous and result.get("legacy_restart") and not rows and not saved_state
                    and result["status"] == "budget_or_lock_blocked"):
                # A blocked zero-request legacy attempt cannot consume the explicit restart.
                # Keep the old confirmed bill/report; never reset or delete API usage.
                db.execute("UPDATE preview_batches SET status=?,report_json=? WHERE signature=?",
                           (previous["status"], previous["report_json"], signature))
            elif not rows and not prior_cost and not saved_state:
                # No request was issued: a later manual run with available budget may try.
                # Never remove usage reservations or charged/ambiguous batch records.
                db.execute("DELETE FROM preview_batches WHERE signature=?", (signature,))
            else:
                retained = saved_state if result["status"] == "budget_or_lock_blocked" else {}
                db.execute("UPDATE preview_batches SET status=?,report_json=?,checkpoint_json=? WHERE signature=?",
                           (result["status"], json.dumps(result, ensure_ascii=False),
                            json.dumps(retained, ensure_ascii=False), signature))
        if db:
            db.close()
    return result


def save_report(root, result):
    root = Path(root)
    if (root / "reports").is_symlink():
        raise ValueError("Refusing linked reports directory")
    atomic_write(root / "reports" / "news-preview.json", json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    text = "真实新闻预览（未发布）\n状态：" + result["status"] + "\n" + result.get("message", "") + "\n"
    text += collection_summary(result)
    if result.get("failure_stage"):
        text += "停止阶段：" + result["failure_stage"] + "\n原因：" + result.get("budget_block_reason", result.get("error_code", "unknown")) + "\n"
    text += "本次付费请求数：" + str(result["billable_requests_attempted"]) + "\n"
    text += "未确认请求数：" + str(result["unresolved_request_count"]) + "\n"
    if result.get("request_budgets") and result.get("budget_block_reason") == "budget":
        budget = result["request_budgets"][-1]
        text += "该阶段保守预留：$" + str(budget["required_reservation_usd"]) + "；剩余额度：$" + str(budget["available_usd"]) + "\n"
    if result.get("saved_next_stage"):
        text += "已保存私有检查点，下次可从 " + result["saved_next_stage"] + " 接续；未审核正文不显示。\n"
    for post in result["preview_posts"]:
        text += "\n质量分：" + str(post["quality_score"]) + "\n" + post["text"] + "\n"
    text += "\n本次计费或预留上界：$" + str(result["cost_or_reserved_upper_bound_usd"]) + "\n"
    text += "该批次累计计费或预留上界：$" + str(result["batch_cost_total_usd"]) + "\n"
    atomic_write(root / "reports" / "news-preview.txt", text)


def public_preview(raw):
    """Validate a display-only candidate result; never expose internal fields.

    Local report fields are untrusted. Return a validated public allowlist, never an
    exception body, checkpoint, private approval, claim metadata or filesystem path.
    """
    try:
        if not isinstance(raw, dict):
            return None
        statuses = {"completed", "already_previewed", "collection_only", "no_recent_news",
                    "no_selected_topics", "no_valid_drafts", "preview_failed", "response_unconfirmed",
                    "budget_or_lock_blocked", "unresolved_previous_test", "previous_preview_incomplete",
                    "legacy_preview_incomplete"}
        status = raw.get("status")
        maximum = raw.get("maximum_preview_posts", 1)
        posts, sources = raw.get("preview_posts", []), raw.get("news_sources", [])
        if (status not in statuses or type(maximum) is not int or not 1 <= maximum <= 5
                or not isinstance(posts, list) or len(posts) > maximum
                or not isinstance(sources, list) or len(sources) > 256
                or raw.get("public_posts_created", 0) != 0
                or raw.get("buffer_accessed", False) is not False
                or raw.get("production_database_accessed", False) is not False
                or (posts and status not in {"completed", "already_previewed"})):
            return None
        def text(value, maximum):
            if (not isinstance(value, str) or not value or len(value) > maximum
                    or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", value)
                    or re.search(r"(?:/Users/|/private/|/home/|/tmp/|[A-Za-z]:\\)", value)):
                raise ValueError("Invalid public display text")
            return value
        public_sources = []
        for source in sources:
            item = {"id": text(source["id"], 128), "source": text(source["source"], 128),
                    "title": text(source["title"], 4096), "url": source["url"],
                    "published_at": source["published_at"]}
            public_url(item["url"], resolve=False)
            if not parse_date(item["published_at"]):
                return None
            public_sources.append(item)
        source_ids = {source["id"] for source in public_sources}
        source_urls = {source["id"]: source["url"] for source in public_sources}
        public_posts = []
        for post in posts:
            score, ids = post.get("quality_score"), post.get("source_ids")
            if (post.get("status") != "preview_only" or type(score) not in (int, float)
                    or not math.isfinite(score) or not 0 <= score <= 100
                    or not isinstance(ids, list) or not ids or len(ids) > 256
                    or any(not isinstance(i, str) or i not in source_ids for i in ids)):
                return None
            public_post = {"topic_id": text(post["topic_id"], 128),
                                 "topic": text(post["topic"], 4096), "text": text(post["text"], 120000),
                                 "quality_score": score, "status": "preview_only", "source_ids": ids}
            source_lines = {line.strip() for line in public_post["text"].splitlines()}
            origins = {source_urls[source_id] for source_id in ids if source_urls[source_id] in source_lines}
            media = [{key: item[key] for key in ("type", "url", "source_url")}
                     for item in normalize_media(post.get("media"))
                     if item["source_url"] in origins][:4]
            if media:
                public_post["media"] = media
            public_posts.append(public_post)
        public = {"status": status, "maximum_preview_posts": maximum,
                  "qualified_posts": len(public_posts), "preview_posts": public_posts,
                  "news_sources": public_sources, "public_posts_created": 0,
                  "buffer_accessed": False, "production_database_accessed": False}
        if type(raw.get("qualified_posts", 0)) is not int or raw.get("qualified_posts", 0) != len(public_posts):
            return None
        for name, cap in (("billable_requests_attempted", 3), ("unresolved_request_count", 3),
                          ("eligible_news_items", 256), ("selected_topics", 5),
                          ("generated_drafts", 5), ("locally_valid_drafts", 5),
                          ("curated_sources_used", 10)):
            value = raw.get(name, 0)
            if type(value) is not int or not 0 <= value <= cap:
                return None
            public[name] = value
        stages = raw.get("stages", [])
        if not isinstance(stages, list) or len(stages) > 3:
            return None
        public_stages, seen_stages = [], set()
        for row in stages:
            name = row.get("stage")
            if name not in {"rank", "compose", "audit"} or name in seen_stages:
                return None
            seen_stages.add(name)
            safe = {"stage": name}
            billing = row.get("billing_status")
            if billing not in {"charged", "charged_upper_bound", "usage_unconfirmed"}:
                return None
            safe["billing_status"] = billing
            for field, bound in (("elapsed_seconds", 86400), ("cost_or_upper_bound_usd", 1000000)):
                if field in row:
                    value = row[field]
                    if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= bound:
                        return None
                    safe[field] = value
            for field in ("input_tokens", "output_tokens", "cached_input_tokens", "cache_write_tokens",
                          "reasoning_tokens_already_in_output"):
                if field in row:
                    value = row[field]
                    if value is not None and (type(value) is not int or not 0 <= value <= 1000000):
                        return None
                    safe[field] = value
            public_stages.append(safe)
        public["stages"] = public_stages
        for name in ("cost_or_reserved_upper_bound_usd", "batch_cost_total_usd"):
            value = raw.get(name, 0)
            if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
                return None
            public[name] = value
        finished = parse_date(raw.get("finished_at_utc"))
        if not finished:
            return None
        public["finished_at_utc"] = iso(finished)
        encoded = json.dumps(public, ensure_ascii=False)
        if sensitive(encoded) or any(
                len(secret) >= 8 and secret in encoded for name, secret in os.environ.items()
                if any(marker in name.upper() for marker in ("KEY", "TOKEN", "PASSWORD", "SECRET", "DATABASE_URL"))):
            return None
        return public
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return None


def latest_preview(root):
    """Read the atomic latest report without credentials, network or ledger access."""
    directory = Path(root) / "reports"
    path = directory / "news-preview.json"
    try:
        if directory.is_symlink() or path.is_symlink() or not path.is_file() or path.stat().st_size > 1500000:
            return None
        return public_preview(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        return None


def collection_summary(result):
    labels = {"older_than_window": "超过时效", "missing_or_ambiguous_date": "日期不完整",
              "future_date": "异常未来日期", "political_or_operator_excluded": "政治/自定义排除",
              "missing_title": "缺标题", "insufficient_summary": "摘要不足",
              "credential_like_text": "敏感文字", "article_url_or_item_invalid": "地址/字段无效",
              "eligible": "初筛合格"}
    lines = []
    for row in result.get("source_diagnostics", []):
        if row["status"] == "unavailable":
            lines.append(row["source"] + "：读取失败（" + row["reason"] + "）")
        else:
            counts = "、".join(labels.get(k, k) + str(v) for k, v in row["filter_counts"].items())
            lines.append(row["source"] + "：采样" + str(row["sampled_items"]) + "条；" + (counts or "源为空"))
    if result.get("post_collection_filter_counts"):
        lines.append("复查筛选：" + json.dumps(result["post_collection_filter_counts"], ensure_ascii=False))
    return "\n".join(lines) + ("\n" if lines else "")
