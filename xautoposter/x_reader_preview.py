"""Fixed local X preview artifacts, isolated from AI, Buffer and production DB."""

import copy
import json
from datetime import timedelta
from pathlib import Path

from .security import atomic_write, local_file_lock
from .util import iso, parse_date
from .x_trends import validate_tracker

MAX_BYTES = 6_000_000


def preview_config(cfg):
    result = copy.deepcopy(cfg)
    result["x_tracking"] = validate_tracker(cfg.get("x_tracking"))
    result["x_tracking"]["backend"] = "agent_reach"
    return result


def report_directory(root, *, create=False):
    root = Path(root).absolute()
    directory = root / "reports"
    if root.is_symlink() or directory.is_symlink() or any(p.is_symlink() for p in root.parents):
        raise ValueError("Unsafe X preview artifact location")
    if create:
        directory.mkdir(parents=True, exist_ok=True)
    return directory


def _read(root, name):
    path = report_directory(root) / name
    if not path.exists():
        return None
    if path.is_symlink() or path.stat().st_size > MAX_BYTES:
        raise ValueError("Invalid X preview artifact")
    result = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(result, dict):
        raise ValueError("Invalid X preview artifact")
    return result


def preview_evidence(cfg, root, now):
    from .x_cli_tracking import validate_cli_report
    current = preview_config(cfg)
    report = validate_cli_report(_read(root, "x-cli-preview.json"), current, now, allow_manual=True)
    attempt = validate_cli_report(_read(root, "x-cli-last-attempt.json"), current, now, allow_manual=True)
    return report, attempt


def reader_overview(cfg, root, now):
    from .x_cli_tracking import public_cli_report
    report, attempt = preview_evidence(cfg, root, now)
    return public_cli_report(report, preview_config(cfg), now, latest_attempt=attempt)


def manual_preview_sources(report, cfg, now, limit=10):
    """Saved manual originals for an explicitly invoked isolated AI preview only.

    This function never changes either gate or turns a manual report into a
    production snapshot. News IDs keep the immutable post URL; author words and
    observation metadata remain separate for the existing evidence checks.
    """
    from .collectors import Collector
    from .util import digest
    from .x_cli_tracking import EVIDENCE_NOTICE, SCOPE_NOTICE, validate_cli_report
    if type(limit) is not int or not 0 <= limit <= 10:
        raise ValueError("Invalid X preview source limit")
    checked = validate_cli_report(report, cfg, now, allow_manual=True)
    settings = validate_tracker(cfg.get("x_tracking"))
    if (not limit or not checked or not checked["manual_preview"] or checked["status"] != "sampled"
            or parse_date(checked["observed_at"]) < now - timedelta(hours=settings["max_snapshot_age_hours"])):
        return [], {}
    index = {row["id"]: row for row in checked["records"]}
    sources, contexts = [], {}
    for topic in checked["topics"]:
        if not topic["eligible"] or topic["history_match"]:
            continue
        rows = [index[post_id] for post_id in topic["record_ids"] if index[post_id]["context_complete"]]
        if not rows:
            continue
        row = max(rows, key=lambda item: (item["created_at"], item["id"]))
        url = "https://x.com/i/web/status/" + row["id"]
        author = row["author_handle"] or row["author_id"]
        source = {"id": "manual-x-" + row["id"], "kind": "manual", "enabled": True,
                  "url": url, "allowed_domains": ["x.com"], "publisher": "X公开作者:" + author,
                  "trust": 0.9, "primary": True, "note": SCOPE_NOTICE + " " + EVIDENCE_NOTICE}
        if any(existing["id"] == source["id"] for existing in cfg["sources"]):
            continue
        item = {"title": "X 公开作者 " + author + "：" + row["text"].splitlines()[0][:240],
                "url": url, "summary": "作者公开原帖，仅证明作者发言，不是独立事实核验。\n" + row["text"],
                "published_at": row["created_at"]}
        if not Collector(None, cfg).convert(source, item, now):
            continue
        sources.append({"source": source, "item": item})
        contexts[digest(url)] = {"original_url": row["url"], "author_id": row["author_id"],
            "author_handle": row["author_handle"], "author_name": row["author_name"],
            "created_at": row["created_at"], "observed_at": row["observed_at"],
            "metrics": copy.deepcopy(row["metrics"]), "observations": copy.deepcopy(row["observations"]),
            "growth": copy.deepcopy(row["growth"]), "score": topic["score"], "scope": checked["scope"],
            "scope_notice": SCOPE_NOTICE, "evidence_scope": EVIDENCE_NOTICE,
            "hotspot_topic_id": topic["topic_id"], "hotspot": copy.deepcopy(topic)}
        if len(sources) >= limit:
            break
    return sources, contexts


def reader_diagnostic(cfg, root):
    from .agent_reach_x import probe_backend
    from .x_reader_config import read_credentials
    options = validate_tracker(cfg.get("x_tracking"))["agent_reach"]
    try:
        credentials = read_credentials(root)
    except (ValueError, OSError, UnicodeError):
        credentials = {}
    raw = probe_backend(credentials=credentials, reader=options["reader"])
    fields = ("status", "reason", "installed", "version", "supported_version", "available",
              "credential_present", "online_verified", "browser_credentials_accessed",
              "upstream_commit", "agent_reach_commit")
    shown = {name: raw[name] for name in fields if name in raw}
    shown.update(backend=options["reader"], x_read_calls_this_execution=0, ai_calls=0,
                 publication_calls=0, production_database_accessed=False)
    return shown


def collect_preview(cfg, root, now, *, reader=None):
    """An explicit user action; never enables tracking or touches production."""
    from .agent_reach_x import ReadOnlyXBackend
    from .x_cli_tracking import collect_cli_sample
    from .x_reader_config import read_credentials
    current = preview_config(cfg)
    options = current["x_tracking"]["agent_reach"]
    directory = report_directory(root, create=True)
    with local_file_lock(directory / "x-cli-preview.lock") as acquired:
        if not acquired:
            raise ValueError("Another X preview is already collecting")
        previous, attempt = preview_evidence(current, root, now)
        failed_at = parse_date(attempt.get("checked_at")) if attempt else None
        if (attempt and attempt["status"] == "failed" and failed_at
                and now < failed_at + timedelta(minutes=options["failure_cooldown_minutes"])):
            return previous, attempt
        if reader is None:
            try:
                credentials = read_credentials(root)
            except (ValueError, OSError, UnicodeError):
                credentials = {}
            reader = ReadOnlyXBackend(credentials=credentials,
                                     timeout_seconds=options["timeout_seconds"],
                                     max_requests=options["max_requests"], reader=options["reader"])
        report = collect_cli_sample(current, reader, now, previous=previous, manual_preview=True)
        encoded = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        if len(encoded.encode()) > MAX_BYTES:
            raise ValueError("X preview artifact exceeds resource bound")
        atomic_write(directory / "x-cli-last-attempt.json", encoded)
        if report["status"] == "sampled":
            atomic_write(directory / "x-cli-preview.json", encoded)
            previous = report
        return previous, report


def status_summary(report):
    """No original text, paths, environment, or exception bodies in CLI/CI logs."""
    shown = {name: report.get(name) for name in (
        "status", "reason", "checked_at", "observed_at", "sample_count",
        "requests_attempted", "requests_completed", "manual_preview",
    )} | {"ai_calls": 0, "publication_calls": 0,
         "production_database_accessed": False, "reported_at": iso(parse_date(report["checked_at"]))}
    if isinstance(report.get("latest_attempt"), dict):
        shown["latest_attempt"] = {name: report["latest_attempt"].get(name)
                                   for name in ("status", "reason", "checked_at")}
    return shown
