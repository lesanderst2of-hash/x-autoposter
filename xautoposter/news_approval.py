"""Private, reproducible approval receipts. Feedback JSON is never a publish input."""

import json
import os
import sqlite3
from pathlib import Path
from urllib.parse import urlsplit

from .ai import AUDIT, COMPOSE, RANK, validate_schema
from .editorial import POLICY_VERSION
from .publication import publication_for
from .quality import draft_check, eligible_clusters, review_passes
from .security import public_url, sensitive
from .util import canonical_url, digest, iso, normalize, parse_date


# Frozen historical writers from before semantic style reviews. Later writer
# upgrades must never expand the missing-field compatibility window.
_LEGACY_STYLE_WRITERS = frozenset({
    "zh-conversation-1", "zh-conversation-2-categories", "zh-project-conversation-3",
    "zh-contextual-interaction-4", "zh-evidence-led-variety-5",
})


class ApprovalError(ValueError):
    def __init__(self, reason):
        super().__init__("Private news approval unavailable or invalid")
        self.reason = reason


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def policy_fingerprint(cfg):
    return digest(json.dumps({**{k: cfg[k] for k in ("editorial", "collection", "sources")},
                              "editorial_guard": POLICY_VERSION}, sort_keys=True, ensure_ascii=False))


def _legacy_content_schema(schema):
    """Only the previously approved schema without editorial-purpose metadata."""
    return {**schema,
            "properties": {k: v for k, v in schema["properties"].items() if k != "content_type"},
            "required": [k for k in schema["required"] if k != "content_type"]}


def _approved_v1_quote_schema(schema):
    """Read an old private quote approval; new model schemas never accept quote."""
    return {**schema, "properties": {**schema["properties"],
            "content_type": {"type": "string", "enum": ["quote"]}}}


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS preview_approvals (
        signature TEXT PRIMARY KEY, policy_hash TEXT NOT NULL, approved_at TEXT NOT NULL,
        receipt_hash TEXT NOT NULL, receipt_json TEXT NOT NULL)""")


def store(db, signature, cfg, news, draft, review, audit_usage_id, now):
    # Free-form model explanations can contain source-injected secrets; retain only checks.
    review = {**review, "reason": ""}
    # New receipts require the explicit semantic style decision. Old approved
    # receipts remain readable without rerunning a paid model or rewriting text.
    validate_schema({"reviews": [review]}, AUDIT)
    if not review_passes(review, cfg):
        raise ApprovalError("audit_not_passed")
    receipt = {"receipt_version": 2, "signature": signature, "policy_hash": policy_fingerprint(cfg),
               "model": cfg["ai"]["model"], "approved_at": iso(now), "audit_usage_id": audit_usage_id,
               "news": news, "draft": draft, "review": review}
    if sensitive(receipt):
        raise ApprovalError("sensitive_approval")
    data = encoded(receipt)
    if len(data.encode()) > 200000:
        raise ApprovalError("approval_too_large")
    initialize(db)
    db.execute("INSERT INTO preview_approvals VALUES(?,?,?,?,?) ON CONFLICT DO NOTHING",
               (signature, receipt["policy_hash"], iso(now), digest(data), data))


def validate(receipt, cfg, now, *, due=None, recent=()):
    from .news_preview import approval_signature_matches, usable_news

    try:
        keys = {"receipt_version", "signature", "policy_hash", "model", "approved_at",
                "audit_usage_id", "news", "draft", "review"}
        if not isinstance(receipt, dict) or set(receipt) != keys or type(receipt["receipt_version"]) is not int or receipt["receipt_version"] not in (1, 2):
            raise ApprovalError("invalid_approval")
        if receipt["model"] != cfg["ai"]["model"] or receipt["model"] != "gpt-6.1-sol":
            raise ApprovalError("model_changed")
        if receipt["policy_hash"] != policy_fingerprint(cfg):
            raise ApprovalError("editorial_or_sources_changed")
        approved = parse_date(receipt["approved_at"])
        if not approved or approved > now:
            raise ApprovalError("invalid_approval_date")
        if sensitive(receipt):
            raise ApprovalError("sensitive_approval")
        news = receipt["news"]
        if not isinstance(news, list) or not 1 <= len(news) <= cfg["collection"]["max_candidates"]:
            raise ApprovalError("invalid_sources")
        sources = {s["id"]: s for s in cfg["sources"] if s.get("enabled") and s["kind"] in ("rss", "json")
                   and not s.get("token_env")}
        for item in news:
            source = sources.get(item["source_id"])
            if (not source or item["url"] != canonical_url(item["url"])
                    or item["id"] != digest(item["url"])
                    or item["title_hash"] != digest(normalize(item["title"]))
                    or type(item["trust"]) not in (int, float) or item["trust"] != source["trust"]
                    or type(item["primary_source"]) is not int
                    or item["primary_source"] != int(source.get("primary", False))
                    or item["publisher"] != source.get("publisher", urlsplit(item["url"]).hostname)):
                raise ApprovalError("source_metadata_changed")
            public_url(item["url"], source["allowed_domains"], resolve=False)
        if not approval_signature_matches(receipt["signature"], news, cfg):
            raise ApprovalError("source_signature_changed")
        draft, review = receipt["draft"], receipt["review"]
        if not isinstance(draft, dict) or not isinstance(draft.get("cluster"), dict):
            raise ApprovalError("invalid_draft")
        cluster = draft["cluster"]
        rank_schema = RANK["properties"]["clusters"]["items"]
        compose_schema = COMPOSE["properties"]["posts"]["items"]
        legacy = "content_type" not in draft and "content_type" not in cluster
        if legacy:
            # A writer upgrade does not require regenerating approved content.
            # Keep its absent category absent, never guess a historical label.
            rank_schema = _legacy_content_schema(rank_schema)
            compose_schema = _legacy_content_schema(compose_schema)
        elif draft.get("content_type") == cluster.get("content_type") == "quote":
            # Preserve the approved text and the old label without turning it
            # into a new semantic category. The actual native wire is rechecked.
            rank_schema = _approved_v1_quote_schema(rank_schema)
            compose_schema = _approved_v1_quote_schema(compose_schema)
        if (set(draft) != set(compose_schema["required"]) | {"text", "cluster"}
                or set(cluster) != set(rank_schema["required"]) | {"topic_id", "news"}):
            raise ApprovalError("invalid_draft")
        raw_cluster = {k: cluster[k] for k in rank_schema["required"]}
        validate_schema(raw_cluster, rank_schema)
        raw_draft = {k: draft[k] for k in compose_schema["required"]}
        validate_schema(raw_draft, compose_schema)
        if not legacy and draft["content_type"] != cluster["content_type"]:
            raise ApprovalError("content_type_mismatch")
        approval_review = review
        if receipt["receipt_version"] == 1 and "style_issue" not in review:
            # Only the historical stored-approval path accepts the exact old
            # schema. Fresh API responses and v2 receipts always require style.
            if (":" in receipt["signature"]
                    and receipt["signature"].partition(":")[0] not in _LEGACY_STYLE_WRITERS):
                raise ApprovalError("invalid_approval")
            schema = AUDIT["properties"]["reviews"]["items"]
            old_schema = {**schema,
                          "properties": {k: v for k, v in schema["properties"].items()
                                         if k != "style_issue"},
                          "required": [k for k in schema["required"] if k != "style_issue"]}
            validate_schema(review, old_schema)
            approval_review = {**review, "style_issue": "none"}
        else:
            validate_schema({"reviews": [review]}, AUDIT)
        if draft["key"] != cluster["key"] or review["key"] != draft["key"] or not review_passes(approval_review, cfg):
            raise ApprovalError("audit_not_passed")
        selected = eligible_clusters([raw_cluster], news, cfg, list(recent))
        if len(selected) != 1 or selected[0] != cluster:
            raise ApprovalError("topic_or_evidence_changed")
        when = due or now
        if when < now or len(usable_news(cluster["news"], cfg, when)) != len(cluster["news"]):
            raise ApprovalError("sources_expired_or_excluded")
        checked, reason = draft_check(raw_draft, selected[0], cfg, list(recent))
        if not checked or checked["text"] != draft["text"]:
            raise ApprovalError(reason or "public_text_changed")
        if not legacy and checked["content_type"] == "quote":
            publication = publication_for({"text": checked["text"], "evidence_json": {
                "news": cluster["news"], "claims": checked["claims"]}})
            if not publication["quote_id"]:
                raise ApprovalError("native_quote_required")
        return checked
    except ApprovalError:
        raise
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        raise ApprovalError("invalid_approval") from None


def load(root, cfg, now, *, signature=None, due=None, recent=()):
    directory = Path(root) / "reports"
    path = directory / "ai-cost-tests.db"
    if directory.is_symlink() or path.is_symlink() or not path.is_file():
        raise ApprovalError("missing_private_ledger")
    if os.name != "nt" and path.stat().st_mode & 0o077:
        raise ApprovalError("ledger_permissions")
    conn = None
    try:
        # Truly read-only: do not create a ledger or initialize/repair a missing receipt.
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        if conn.execute("SELECT id FROM api_usage WHERE provider='openai' AND result='reserved' LIMIT 1").fetchone():
            raise ApprovalError("unresolved_ai_usage")
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "preview_batches" not in tables:
            raise ApprovalError("no_approved_news")
        if conn.execute("SELECT signature FROM preview_batches WHERE status='in_progress' LIMIT 1").fetchone():
            raise ApprovalError("incomplete_ai_preview")
        if "preview_approvals" not in tables:
            raise ApprovalError("no_approved_news")
        query = "SELECT a.* FROM preview_approvals a JOIN preview_batches b ON b.signature=a.signature WHERE b.status='completed'"
        params = (signature,) if signature else (policy_fingerprint(cfg),)
        query += " AND a.signature=?" if signature else " AND a.policy_hash=? ORDER BY a.approved_at DESC LIMIT 1"
        row = conn.execute(query, params).fetchone()
        if not row:
            raise ApprovalError("no_approved_news")
        data = row["receipt_json"]
        if len(data.encode()) > 200000 or digest(data) != row["receipt_hash"]:
            raise ApprovalError("approval_integrity")
        receipt = json.loads(data)
        if receipt["signature"] != row["signature"] or receipt["policy_hash"] != row["policy_hash"]:
            raise ApprovalError("approval_integrity")
        audit = conn.execute("SELECT * FROM api_usage WHERE id=?", (receipt["audit_usage_id"],)).fetchone()
        if (not audit or audit["provider"] != "openai" or audit["stage"] != "audit"
                or audit["model"] != receipt["model"] or audit["result"] not in ("charged", "charged_upper_bound")
                or not parse_date(audit["created_at"]) or parse_date(audit["created_at"]) > parse_date(receipt["approved_at"])):
            raise ApprovalError("audit_usage_not_confirmed")
        return receipt, validate(receipt, cfg, now, due=due, recent=recent)
    except ApprovalError:
        raise
    except (OSError, sqlite3.DatabaseError, ValueError, KeyError, TypeError):
        raise ApprovalError("private_approval_unreadable") from None
    finally:
        if conn:
            conn.close()
