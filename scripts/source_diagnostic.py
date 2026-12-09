#!/usr/bin/env python3
"""Keyless RSS diagnostics for an existing XAutoposter project; never publish."""

import argparse
import json
import re
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

VERSION = "1.3.0"
ROOT = Path(__file__).resolve().parents[1]
DIAGNOSTIC_HOURS = 168
CONTENT_TYPES = {"application/rss+xml", "application/atom+xml", "application/xml", "text/xml", "text/html", "application/json"}
NETWORK_CODES = {"dns_failed", "dns_empty", "dns_result_limit", "non_public_dns", "tls_certificate", "tls_handshake", "network_timeout", "connection_refused", "http_protocol", "network_unconfirmed"}
RESPONSE_CODES = {"response_size_limit"}
REASON_LABELS = {
    "response_size_limit": "响应超过2MB安全上限，未解析正文",
    "network_timeout": "网络请求超时",
    "dns_failed": "域名解析失败",
    "tls_certificate": "证书验证失败",
    "tls_handshake": "TLS连接失败",
    "connection_refused": "连接被拒绝",
    "rate_limited": "来源限流",
    "redirect_not_followed": "来源返回重定向，未自动跟随",
    "transport_or_response_error": "请求或响应失败，原因尚不明确",
}


def dependencies():
    # These modules do not load .env or initialize AI/Buffer/database clients.
    from xautoposter import __version__
    from xautoposter.collectors import Collector, RSS_XML_POLICY_VERSION, XMLPolicyError, parse_rss, safe_xml_root, validate_url
    from xautoposter.config import load
    from xautoposter.editorial import news_blocked
    from xautoposter.security import OutboundPolicyError, atomic_write, sensitive
    from xautoposter.transport import HTTP, RemoteError, network_error_kind
    from xautoposter.source_migrations import cloudflare_feed_scope
    from xautoposter.util import clean_text, iso, now_utc, parse_date
    return SimpleNamespace(
        Collector=Collector, parse_rss=parse_rss, validate_url=validate_url,
        safe_xml_root=safe_xml_root, XMLPolicyError=XMLPolicyError, RSS_XML_POLICY_VERSION=RSS_XML_POLICY_VERSION,
        load=load, news_blocked=news_blocked, OutboundPolicyError=OutboundPolicyError,
        atomic_write=atomic_write, sensitive=sensitive, HTTP=HTTP, RemoteError=RemoteError,
        network_error_kind=network_error_kind, clean_text=clean_text, iso=iso,
        now_utc=now_utc, parse_date=parse_date, project_version=__version__,
        cloudflare_feed_scope=cloudflare_feed_scope,
    )


def failure_reason(error, phase, dep):
    """Return fixed codes only; never export exception text, headers or URLs."""
    if isinstance(error, dep.XMLPolicyError):
        return error.code if error.code in {"xml_size_limit", "xml_structure_limit", "xml_declarations_blocked", "html_instead_of_rss", "unexpected_xml_document"} else "xml_policy_rejected"
    if isinstance(error, dep.OutboundPolicyError):
        return error.code if error.code in NETWORK_CODES else "outbound_policy_rejected"
    if isinstance(error, dep.RemoteError):
        if type(error.status) is int and 300 <= error.status < 400:
            return "redirect_not_followed"
        if error.status == 429:
            return "rate_limited"
        if error.kind in NETWORK_CODES | RESPONSE_CODES:
            return error.kind
        return "http_error" if error.status else "transport_or_response_error"
    if isinstance(error, UnicodeError):
        return "unsupported_feed_encoding"
    if isinstance(error, ET.ParseError):
        return "invalid_xml"
    if isinstance(error, ValueError):
        return {"address_check": "source_address_rejected", "fetch": "transport_policy_rejected"}.get(phase, "feed_format_rejected")
    kind = dep.network_error_kind(error)
    return kind if kind in NETWORK_CODES and kind != "network_unconfirmed" else "operation_failed"


def item_reason(src, item, cfg, now, dep):
    """Explain the existing collector's local filters without changing them."""
    if not isinstance(item, dict):
        return "invalid_item"
    try:
        published = dep.parse_date(item.get("published_at"))
        if not published:
            return "missing_or_ambiguous_date"
        c = cfg["collection"]
        if published > now + timedelta(minutes=c["future_tolerance_minutes"]):
            return "future_date"
        if published < now - timedelta(hours=c["max_age_hours"]):
            return "older_than_window"
        converted = dep.Collector(None, cfg).convert(src, item, now)
        if converted is not None:
            return "eligible"
        title = dep.clean_text(item.get("title", ""))
        summary = dep.clean_text(item.get("summary", ""))
        if dep.news_blocked({"title": title, "summary": summary}, cfg):
            return "political_or_operator_excluded"
        if not title:
            return "missing_title"
        summary = summary[:c["max_source_chars"]]
        if len(summary) < 40:
            return "insufficient_summary"
        if dep.sensitive(title[:300] + " " + summary):
            return "credential_like_text"
        return "other_local_filter"
    except (ValueError, KeyError, TypeError, OverflowError):
        return "article_url_or_item_invalid"


def inspect_source(src, cfg, http, now, dep):
    row = {"source": src["id"], "eligible_recent_items": 0}
    if scope := dep.cloudflare_feed_scope(src):
        row["configured_feed_scope"] = scope
    if src["kind"] != "rss" or src.get("token_env"):
        row["status"] = "skipped_authenticated_or_non_rss_source"
        return row
    phase = "address_check"
    try:
        dep.validate_url(src["url"], src["allowed_domains"])
        phase = "fetch"
        # No Authorization headers, proxy inherited from the environment, or API keys.
        body, headers = http.request(src["url"], safe_read=True, attempts=2)
        phase = "rss_parse"
        media = str(headers.get("Content-Type", "")).split(";", 1)[0].strip().lower()
        row["content_type"] = media if media in CONTENT_TYPES else ("other" if media else "not_provided")
        row["response_bytes"] = len(body)
        text = body.decode("utf-8-sig")
        upper = text.upper()
        row["doctype_present"] = "<!DOCTYPE" in upper
        row["entity_declaration_present"] = "<!ENTITY" in upper
        # Production and diagnostics use the same structural XML guard. Markers
        # inside CDATA/comments are data; actual declarations remain forbidden.
        try:
            root = dep.safe_xml_root(body)
        except dep.XMLPolicyError as error:
            if error.code == "xml_declarations_blocked":
                row["actual_xml_declaration_blocked"] = True
                html = bool(re.match(r"\s*(?:<\?xml[^>]+\?>\s*)?<!doctype\s+html(?:\s|>)", text[:1024], re.I))
                if html:
                    row.update(status="unavailable", reason="html_instead_of_rss", error_type="XMLPolicyError")
                    return row
            raise
        row["actual_xml_declaration_blocked"] = False
        if row["doctype_present"] or row["entity_declaration_present"]:
            row["declaration_marker_scope"] = "literal_text_or_comment"
        root_type = root.tag.rsplit("}", 1)[-1].lower()
        if root_type not in ("rss", "feed", "rdf"):
            row.update(status="unavailable", reason="html_instead_of_rss" if root_type == "html" else "unexpected_xml_document", error_type="ValueError")
            return row
        limit = cfg["collection"]["max_items_per_source"]
        items = dep.parse_rss(body, limit)
        row.update(status="read_ok", feed_format=root_type, sample_limit=limit, sampled_items=len(items))
        dates = []
        for item in items:
            try:
                date = dep.parse_date(item.get("published_at"))
            except (ValueError, TypeError, OverflowError):
                date = None
            if date:
                dates.append(date)
        if dates:
            row["newest_claimed_published_at_utc"] = dep.iso(max(dates))
            row["oldest_claimed_published_at_utc"] = dep.iso(min(dates))
        normal = Counter(item_reason(src, item, cfg, now, dep) for item in items)
        wider_cfg = {**cfg, "collection": {**cfg["collection"], "max_age_hours": DIAGNOSTIC_HOURS}}
        wider = Counter(item_reason(src, item, wider_cfg, now, dep) for item in items)
        row["current_window_counts"] = dict(sorted(normal.items()))
        row["eligible_recent_items"] = normal.get("eligible", 0)
        row["diagnostic_7_day_counts"] = dict(sorted(wider.items()))
        row["diagnostic_7_day_eligible_items"] = wider.get("eligible", 0)
    except Exception as error:
        error_type = next((name for name in ("RemoteError", "OutboundPolicyError", "XMLPolicyError", "UnicodeDecodeError", "ParseError", "ValueError", "TimeoutError", "OSError") if any(cls.__name__ == name for cls in type(error).__mro__)), "OperationError")
        row.update(status="unavailable", reason=failure_reason(error, phase, dep), error_type=error_type)
        status = getattr(error, "status", None)
        if type(status) is int and 100 <= status <= 599:
            row["http_status"] = status
    return row


def summarize_checks(rows):
    """Only aggregate bounded local samples; never imply dedup or AI approval."""
    readable = [row for row in rows if row["status"] == "read_ok"]
    counts = Counter()
    for row in readable:
        counts.update(row["current_window_counts"])
    sampled = sum(row["sampled_items"] for row in readable)
    eligible = sum(row["eligible_recent_items"] for row in readable)
    if eligible:
        outcome = "local_candidates_available"
    elif not rows:
        outcome = "no_enabled_sources"
    elif not readable:
        outcome = "no_readable_public_rss"
    elif not sampled:
        outcome = "empty_feed_samples"
    else:
        outcome = "no_eligible_recent_items"
    return {
        "checked_sources": len(rows),
        "readable_sources": len(readable),
        "unavailable_sources": sum(row["status"] == "unavailable" for row in rows),
        "skipped_sources": sum(row["status"] == "skipped_authenticated_or_non_rss_source" for row in rows),
        "sampled_items": sampled,
        "eligible_recent_items": eligible,
        "diagnostic_7_day_eligible_items": sum(row["diagnostic_7_day_eligible_items"] for row in readable),
        "current_window_counts": dict(sorted(counts.items())),
        "outcome": outcome,
        "cross_source_dedup_performed": False,
        "ai_approval_performed": False,
    }


def diagnose(cfg, http, now, *, dep=None, progress=None):
    dep = dep or dependencies()
    result = {
        "diagnostic_version": VERSION,
        "project_version": dep.project_version,
        "rss_xml_policy": dep.RSS_XML_POLICY_VERSION,
        "checked_at_utc": dep.iso(now),
        "ai_calls": 0,
        "buffer_calls": 0,
        "credentials_read": False,
        "configuration_changed": False,
        "public_posts_created": 0,
        "current_window_hours": cfg["collection"]["max_age_hours"],
        "current_window_cutoff_utc": dep.iso(now - timedelta(hours=cfg["collection"]["max_age_hours"])),
        "diagnostic_only_window_hours": DIAGNOSTIC_HOURS,
        "source_checks": [],
    }
    # Public feeds are independent: one failure cannot discard other results.
    for src in cfg["sources"]:
        if not src.get("enabled"):
            continue
        if progress:
            progress("正在诊断 " + src["id"] + "…")
        result["source_checks"].append(inspect_source(src, cfg, http, now, dep))
    result["summary"] = summarize_checks(result["source_checks"])
    result["note"] = "仅检查公开 RSS；七天窗口只用于诊断，不改变生产时效规则。统计基于每源有限样本，尚未跨源去重或进行 AI 审核，不代表 X 热度或可发布数量。报告不含新闻正文、密钥、账号信息或原始错误文本。"
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description="检查公开 RSS；不读取密钥、不调用 AI、不发布、不修改配置。")
    parser.add_argument("--project", type=Path, default=ROOT, help="已安装项目路径；默认当前项目")
    args = parser.parse_args(argv)
    project = args.project.expanduser().absolute()
    for relative in ("config/settings.json", "xautoposter/collectors.py", "xautoposter/transport.py"):
        path = project / relative
        if not path.is_file() or path.is_symlink():
            print("未找到完整项目，请确认桌面 x-autoposter 文件夹；没有读取密钥或联网。", flush=True)
            return 2
    sys.path.insert(0, str(project))
    print("公开 RSS 详细诊断：不会读取 .env，不调用 AI，不发布，不改配置…", flush=True)
    try:
        dep = dependencies()
        cfg = dep.load(project / "config/settings.json")
        result = diagnose(cfg, dep.HTTP(timeout=12), dep.now_utc(), dep=dep, progress=lambda line: print(line, flush=True))
        report = project / "reports/source-diagnostic.json"
        dep.atomic_write(report, json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    except Exception:
        print("诊断无法完成，请检查项目是否为 v1.6.3、配置是否有效，以及 reports 目录是否可写。没有调用 AI 或发布。", flush=True)
        return 2
    for row in result["source_checks"]:
        extra = "，原因 " + REASON_LABELS.get(row["reason"], row["reason"]) if row.get("reason") else "，七天诊断候选 " + str(row.get("diagnostic_7_day_eligible_items", 0))
        if row.get("configured_feed_scope"):
            extra += "，订阅范围 " + {"global": "全站", "workers_ai_product": "Workers AI产品", "custom": "自定义"}[row["configured_feed_scope"]]
        print(f"{row['source']}: {row['status']}，近期候选 {row['eligible_recent_items']}{extra}", flush=True)
    summary = result["summary"]
    print(f"汇总：{summary['checked_sources']}个来源，{summary['readable_sources']}个可读，{summary['unavailable_sources']}个不可用；{summary['sampled_items']}条采样，当前窗口初筛候选{summary['eligible_recent_items']}条。", flush=True)
    expired = summary["current_window_counts"].get("older_than_window", 0)
    if expired:
        print(f"其中{expired}条超过{result['current_window_hours']}小时；不会改变时效规则。七天统计不是可发布数量。", flush=True)
    print("报告已保存：" + str(report), flush=True)
    print("请发送 source-diagnostic.json；它不包含密钥。", flush=True)
    rss_checks = [row for row in result["source_checks"]
                  if row["status"] != "skipped_authenticated_or_non_rss_source"]
    return 0 if rss_checks and all(row["status"] == "read_ok" for row in rss_checks) else 2


if __name__ == "__main__":
    raise SystemExit(main())
