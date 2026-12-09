"""Explicit local project-source intake. No network, model, DB or publishing calls.

The operator supplies a dated official-source text snapshot. Checks establish
internal consistency and configured provenance, never independent authenticity.
The ordinary rank, factual audit, freshness and publication gates still apply.
"""

import argparse
import json
import os
import stat
from collections import Counter
from datetime import timedelta
from pathlib import Path

from .security import public_url, sensitive
from .util import canonical_url, clean_text, digest, iso, now_utc, parse_date

MAX_BUNDLE_BYTES = 262144
PROJECT_SOURCE_PREFIX = "local-project-"
ENTRY_FIELDS = {
    "project_name", "url", "title", "summary", "published_at", "observed_at", "reviewed_at",
    "snapshot_sha256", "capability_quote", "limitation_quote", "release_status",
    "status_quote", "relationship",
}
CONTEXT_FIELDS = {
    "version", "provenance", "editorial_purpose", "project_name", "official_url",
    "observed_at", "reviewed_at", "snapshot_sha256", "capability_quote",
    "limitation_quote", "release_status", "status_quote", "relationship",
}


class ProjectSourceError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__("Project source rejected")


def validate_source(src):
    if (not isinstance(src.get("id"), str) or not src["id"].startswith(PROJECT_SOURCE_PREFIX)
            or not isinstance(src.get("file"), str) or not src["file"].strip()
            or Path(src["file"]).suffix.lower() != ".json"
            or src.get("primary") is not True
            or not isinstance(src.get("publisher"), str) or not src["publisher"].strip()
            or "token_env" in src or "fields" in src or "items_path" in src):
        raise ProjectSourceError("project_source_configuration")
    public_url(src.get("url"), src["allowed_domains"], resolve=False)


def _read(path):
    path = Path(path)
    if path.is_symlink():
        raise ProjectSourceError("project_bundle_path")
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)), "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BUNDLE_BYTES:
                raise ProjectSourceError("project_bundle_size")
            raw = handle.read(MAX_BUNDLE_BYTES + 1)
        if len(raw) > MAX_BUNDLE_BYTES:
            raise ProjectSourceError("project_bundle_size")
        return json.loads(raw)
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError):
        raise ProjectSourceError("project_bundle_unreadable") from None


def _entry(item, src, now, collection):
    if not isinstance(item, dict) or set(item) != ENTRY_FIELDS:
        raise ProjectSourceError("project_fields_missing_or_unknown")
    if sensitive(item):
        raise ProjectSourceError("project_sensitive_text")
    text_limits = {"project_name": (1, 100), "title": (1, 300),
                   "summary": (40, src.get("max_source_chars", collection["max_source_chars"])),
                   "capability_quote": (8, 1000), "limitation_quote": (8, 1000), "status_quote": (8, 1000)}
    for key, (low, high) in text_limits.items():
        value = item[key]
        if (not isinstance(value, str) or not low <= len(value) <= high
                or clean_text(value) != value):
            raise ProjectSourceError("project_text_incomplete_or_oversize")
    try:
        public_url(item["url"], src["allowed_domains"], resolve=False)
        if canonical_url(item["url"]) != item["url"]:
            raise ValueError("Canonical source URL required")
    except (ValueError, TypeError):
        raise ProjectSourceError("project_official_domain_mismatch") from None
    dates = [parse_date(item[k]) for k in ("published_at", "observed_at", "reviewed_at")]
    published, observed, reviewed = dates
    if not all(dates) or not published <= observed <= reviewed <= now:
        raise ProjectSourceError("project_dates_invalid")
    if published < now - timedelta(hours=collection["max_age_hours"]):
        raise ProjectSourceError("project_evidence_expired")
    if item["snapshot_sha256"] != digest(item["summary"]):
        raise ProjectSourceError("project_snapshot_mismatch")
    if any(item[key] not in item["summary"] for key in ("capability_quote", "limitation_quote", "status_quote")):
        raise ProjectSourceError("project_quote_not_in_snapshot")
    if item["release_status"] not in ("shipped", "preview", "roadmap"):
        raise ProjectSourceError("project_release_status_missing")
    if item["relationship"] not in ("none_declared", "owned_project", "sponsored", "affiliate"):
        raise ProjectSourceError("project_relationship_missing")
    context = {key: item[key] for key in (
        "project_name", "observed_at", "reviewed_at", "snapshot_sha256",
        "capability_quote", "limitation_quote", "release_status", "status_quote", "relationship")}
    context.update(version=1, provenance="operator_reviewed_official_snapshot",
                   editorial_purpose="project_intro", official_url=item["url"])
    return {key: item[key] for key in ("url", "title", "summary", "published_at")} | {"project_context": context}


def _validate_bundle(bundle, src, now, collection):
    if (not isinstance(bundle, dict) or set(bundle) != {"version", "entries"}
            or type(bundle["version"]) is not int or bundle["version"] != 1
            or not isinstance(bundle["entries"], list) or len(bundle["entries"]) > 100):
        raise ProjectSourceError("project_bundle_schema")
    accepted, rejected, seen = [], Counter(), set()
    for item in bundle["entries"]:
        try:
            row = _entry(item, src, now, collection)
            if row["url"] in seen:
                raise ProjectSourceError("project_duplicate_source")
            seen.add(row["url"])
            accepted.append(row)
        except ProjectSourceError as error:
            rejected[error.code] += 1
    return accepted, {"sampled_items": len(bundle["entries"]), "valid_snapshots": len(accepted),
                      "rejection_counts": dict(sorted(rejected.items()))}


def load_project_bundle(src, now, collection):
    validate_source(src)
    return _validate_bundle(_read(src["file"]), src, now, collection)


def prepare_snapshot_digests(src, destination, now, collection):
    """Create a separate private file with missing checksums, never fake review dates."""
    validate_source(src)
    if src.get("enabled") is not False:
        raise ProjectSourceError("project_prepare_requires_disabled_source")
    bundle = _read(src["file"])
    if not isinstance(bundle, dict) or not isinstance(bundle.get("entries"), list):
        raise ProjectSourceError("project_bundle_schema")
    for entry in bundle["entries"]:
        if isinstance(entry, dict) and entry.get("snapshot_sha256") == "" and isinstance(entry.get("summary"), str):
            entry["snapshot_sha256"] = digest(entry["summary"])
    rows, diagnostic = _validate_bundle(bundle, src, now, collection)
    if not rows or diagnostic["rejection_counts"]:
        raise ProjectSourceError("project_prepare_incomplete")
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(destination, flags, 0o600), "w", encoding="utf-8") as handle:
            json.dump(bundle, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
    except OSError:
        raise ProjectSourceError("project_prepare_destination_exists_or_unwritable") from None
    return diagnostic


def context_matches_news(news):
    """Recheck stored metadata against actual source text; no claimed live verification."""
    context = news.get("project_context")
    if not isinstance(context, dict) or set(context) != CONTEXT_FIELDS:
        return False
    return (
        context["version"] == 1 and type(context["version"]) is int
        and context["provenance"] == "operator_reviewed_official_snapshot"
        and context["editorial_purpose"] == "project_intro"
        and context["official_url"] == news.get("url")
        and context["snapshot_sha256"] == digest(news.get("summary", ""))
        and all(isinstance(context[k], str) and len(context[k]) >= 8 and context[k] in news.get("summary", "")
                for k in ("capability_quote", "limitation_quote", "status_quote"))
    )


def current_evidence_reason(news, cfg, now):
    """Revocation check for checkpoints/ready posts, without network or new trust."""
    selected = [row for row in news if row.get("project_context")
                or str(row.get("source_id", "")).startswith(PROJECT_SOURCE_PREFIX)]
    sources = {src["id"]: src for src in cfg.get("sources", [])
               if src.get("kind") == "local_project" and src.get("enabled")}
    snapshots = {}
    for row in selected:
        source_id = row.get("source_id")
        if source_id not in sources or not context_matches_news(row):
            return "project_source_withdrawn"
        if source_id not in snapshots:
            try:
                records, _ = load_project_bundle(sources[source_id], now, cfg["collection"])
            except (ProjectSourceError, ValueError, TypeError):
                return "project_snapshot_unavailable"
            snapshots[source_id] = {item["url"]: item for item in records}
        current = snapshots[source_id].get(row.get("url"))
        if (current is None or any(row.get(key) != current.get(key) for key in (
                "title", "summary", "url", "project_context"))
                or parse_date(row.get("published_at")) != parse_date(current.get("published_at"))):
            return "project_snapshot_changed_or_expired"
    return None


def main(argv=None):
    parser = argparse.ArgumentParser(description="离线检查项目资料包；不联网、不调用 AI、不导入数据库")
    parser.add_argument("--config", default="config/settings.json")
    parser.add_argument("--source-id", required=True)
    parser.add_argument("--now", help="仅离线重放用 UTC 时间；生产始终使用运行时钟")
    parser.add_argument("--prepare-output", help="仅对关闭的来源：补入空校验码并写入新文件，不改原文、日期或配置")
    args = parser.parse_args(argv)
    from .config import load
    cfg = load(args.config)
    sources = [src for src in cfg["sources"] if src["id"] == args.source_id and src["kind"] == "local_project"]
    if len(sources) != 1:
        parser.error("配置中未找到该 local_project 来源")
    now = parse_date(args.now) if args.now else now_utc()
    if now is None:
        parser.error("无效检查时间")
    try:
        if args.prepare_output:
            diagnostic = prepare_snapshot_digests(sources[0], args.prepare_output, now, cfg["collection"])
            rows = range(diagnostic["valid_snapshots"])
        else:
            rows, diagnostic = load_project_bundle(sources[0], now, cfg["collection"])
        result = {"checked_at": iso(now), "source_id": args.source_id,
                  "status": "prepared_local_snapshots" if args.prepare_output else
                            "valid_local_snapshots" if rows else "no_valid_local_snapshots",
                  "enabled": sources[0].get("enabled", False),
                  "live_source_verified": False, "network_calls": 0, "ai_calls": 0,
                  "database_writes": 0, **diagnostic}
    except ProjectSourceError as error:
        result = {"source_id": args.source_id, "status": "rejected", "reason": error.code,
                  "network_calls": 0, "ai_calls": 0, "database_writes": 0}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["status"] in ("valid_local_snapshots", "prepared_local_snapshots") else 2


if __name__ == "__main__":
    raise SystemExit(main())
