import json
from .media import validate_source_media_permissions
import math
import re
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from .models import MODEL_PROFILES, SOL_EFFORTS
from .security import public_url, sensitive
from .scheduling import validate_cron, validate_schedule_mode
from .x_trends import validate_tracker


def load(path="config/settings.json"):
    cfg = json.loads(Path(path).read_text(encoding="utf-8"))
    validate(cfg)
    return cfg


def number(value, low, high, label, integer=False):
    if (
        type(value) not in ((int,) if integer else (int, float))
        or not math.isfinite(value)
        or not low <= value <= high
    ):
        raise ValueError("Invalid configuration: " + label)


def strings(value, label, empty=False):
    if (
        not isinstance(value, list)
        or (not empty and not value)
        or any(not isinstance(x, str) or not x.strip() for x in value)
    ):
        raise ValueError("Invalid string list: " + label)


def validate(c):
    if not isinstance(c, dict) or sensitive(c):
        raise ValueError("Configuration must contain no credentials")
    if "adaptive_content" in c:
        from .adaptive_runtime import runtime_options

        runtime_options(c)
    if "x_tracking" in c:
        validate_tracker(c["x_tracking"])
    reference = c.get("cost_reference")
    if reference is not None:
        if not isinstance(reference, dict) or reference.get("model") not in MODEL_PROFILES:
            raise ValueError("Invalid measured cost reference")
        number(reference["qualified_posts"], 1, 5, "cost_reference.qualified_posts", True)
        number(reference["batch_cost_usd"], 0.000001, 5, "cost_reference.batch_cost_usd")
    s, a, b, e, collection = (c[k] for k in ("schedule", "ai", "buffer", "editorial", "collection"))
    ZoneInfo(s["timezone"])
    for key, low, high in (
        ("max_per_run", 1, 5),
        ("daily_target", 1, 20),
        ("interval_hours", 1, 24),
        ("lead_minutes", 1, 120),
        ("minimum_gap_minutes", 1, 1440),
    ):
        number(s[key], low, high, "schedule." + key, True)
    number(
        s.get("lookahead_hours", s["interval_hours"]), s["interval_hours"], 24, "lookahead_hours"
    )
    strings(s["slots"], "schedule.slots")
    if len(set(s["slots"])) != len(s["slots"]) or any(
        not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", slot) for slot in s["slots"]
    ):
        raise ValueError("Slots must be unique zero-padded HH:MM values")
    validate_schedule_mode(s)
    validate_cron(s["cron_utc"])
    for key, low, high in (
        ("queue_capacity", 1, 10),
        ("page_size", 1, 100),
        ("max_pages", 1, 20),
        ("monthly_request_budget", 1, 3000),
    ):
        number(b[key], low, high, "buffer." + key, True)
    number(b.get("daily_request_budget", 90), 1, 250, "daily_request_budget", True)
    number(b.get("quarter_hour_request_budget", 90), 1, 100, "quarter_hour_request_budget", True)
    number(b["request_timeout_seconds"], 1, 60, "request_timeout_seconds")
    # None means no operator-imposed editorial length cap. The publishing
    # adapter checks the current channel's actual platform allowance.
    if e.get("max_weighted_length") is not None:
        number(e["max_weighted_length"], 1, 25000, "max_weighted_length", True)
    for key in ("min_quality_score", "min_value_score"):
        number(e[key], 0, 100, "editorial." + key)
    number(e["min_trust"], 0, 1, "min_trust")
    strings(e["topics"], "editorial.topics", empty=True)
    for key in ("audience", "language", "persona"):
        if not isinstance(e[key], str) or not e[key].strip():
            raise ValueError("Editorial text required: " + key)
    strings(e.get("blocked_terms", []), "editorial.blocked_terms", empty=True)
    if len(e.get("blocked_terms", [])) > 100 or any(
        len(term) > 100 or not any(ch.isalnum() for ch in term)
        for term in e.get("blocked_terms", [])
    ):
        raise ValueError("Use at most 100 short meaningful blocked terms")
    policy = e.get("content_policy", {})
    if not isinstance(policy, dict) or any(
        policy.get(key, True) is not True for key in ("exclude_politics", "exclude_china_politics")
    ):
        raise ValueError("Current account policy requires political topic exclusions")
    if "positioning" in e and (not isinstance(e["positioning"], str) or not e["positioning"].strip()):
        raise ValueError("Editorial positioning must be nonempty text")
    for key in ("content_lines", "style"):
        if key in e:
            strings(e[key], "editorial." + key)
    if "style_examples" in e:
        strings(e["style_examples"], "editorial.style_examples")
        if len(e["style_examples"]) > 5 or any(len(text) > 3000 for text in e["style_examples"]):
            raise ValueError("Use at most five short editorial style examples")
    if "preferred_body_chars" in e:
        limits = e["preferred_body_chars"]
        if not isinstance(limits, list) or len(limits) != 2:
            raise ValueError("preferred_body_chars needs two character counts")
        for count in limits:
            number(count, 1, 25000, "preferred_body_chars", True)
        if limits[0] > limits[1]:
            raise ValueError("Invalid preferred body character range")
    if type(e["include_source_url"]) is not bool:
        raise ValueError("include_source_url must be boolean")
    if type(e.get("allow_attributed_reposts", False)) is not bool:
        raise ValueError("allow_attributed_reposts must be boolean")
    if e.get("allow_attributed_reposts", False) and not e["include_source_url"]:
        raise ValueError("Attributed reposts require public source URLs")
    if type(e.get("include_source_media", True)) is not bool:
        raise ValueError("include_source_media must be boolean")
    if "source_media_permissions" in e:
        validate_source_media_permissions(e["source_media_permissions"])
    if a["model"] not in MODEL_PROFILES:
        raise ValueError("Model change requires verified token prices and request limits")
    rates = MODEL_PROFILES[a["model"]]
    for key, expected in rates.items():
        value = a.get(key, expected)
        number(value, 0.000001, 1000, "ai." + key)
        if value != expected:
            raise ValueError("AI token rate differs from verified Standard/global price: " + key)
    if a.get("service_tier", "default") != "default":
        raise ValueError("Only Standard service_tier=default has verified budget accounting")
    number(a.get("max_input_tokens_bound", 100000), 1024, 200000, "max_input_tokens_bound", True)
    if a["model"] == "gpt-6.1-sol":
        if a.get("reasoning_effort", "low") not in SOL_EFFORTS:
            raise ValueError("GPT-6.1 Sol requires low/medium/high/xhigh/max reasoning effort")
        if a.get("prompt_cache_mode", "explicit") not in ("explicit", "implicit"):
            raise ValueError("Unknown prompt cache mode")
    elif a.get("reasoning_effort") is not None or a.get("prompt_cache_mode") is not None:
        raise ValueError("This model does not support the configured reasoning/cache options")
    if type(a.get("budget_limits_enabled", True)) is not bool:
        raise ValueError("ai.budget_limits_enabled must be boolean")
    for key in ("monthly_budget_usd", "daily_budget_usd"):
        number(a[key], 0.000001, 5, "ai." + key)
    if a["daily_budget_usd"] > a["monthly_budget_usd"]:
        raise ValueError("Daily AI budget must not exceed monthly budget")
    for key in ("input_usd_per_million", "output_usd_per_million"):
        number(a[key], 0.000001, 1000, "ai." + key)
    number(a["max_output_tokens"], 16, 6000, "max_output_tokens", True)
    stages = a.get("stage_output_tokens", {})
    if not isinstance(stages, dict) or not set(stages) <= {"rank", "compose", "audit"}:
        raise ValueError("Unknown AI stage output token setting")
    for key, value in stages.items():
        number(value, 16, a["max_output_tokens"], "stage_output_tokens." + key, True)
    for key, low, high in (
        ("max_candidates", 1, 30),
        ("max_age_hours", 1, 48),
        ("max_source_chars", 40, 10000),
        ("max_items_per_source", 1, 100),
        ("future_tolerance_minutes", 0, 60),
    ):
        number(collection[key], low, high, "collection." + key, True)
    number(collection.get("max_parallel_sources", 3), 1, 4, "max_parallel_sources", True)
    for key in ("news_days", "runs_days", "dedup_days"):
        number(c["retention"][key], 1, 3650, "retention." + key, True)
    if not isinstance(c["sources"], list) or len(c["sources"]) > 20:
        raise ValueError("sources must be an array of at most 20 sources")
    ids = [src["id"] for src in c["sources"]]
    if len(ids) != len(set(ids)):
        raise ValueError("Source ids must be unique")
    for src in c["sources"]:
        if not isinstance(src["id"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", src["id"]):
            raise ValueError("Use a short identifier for source.id")
        strings(src["allowed_domains"], "allowed_domains")
        if any(
            not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", d) for d in src["allowed_domains"]
        ):
            raise ValueError("Use lowercase plain host names in allowed_domains")
        number(src["trust"], 0, 1, "source.trust")
        if (
            type(src.get("enabled", False)) is not bool
            or type(src.get("primary", False)) is not bool
        ):
            raise ValueError("Source enabled/primary flags must be boolean")
        if "single_item" in src and type(src["single_item"]) is not bool:
            raise ValueError("Source single_item flag must be boolean")
        if "published_timezone" in src and (src["kind"] != "json" or src["published_timezone"] != "UTC"):
            raise ValueError("Only a declared UTC JSON timestamp is supported")
        if "max_source_chars" in src:
            number(src["max_source_chars"], 40, 10000, "source.max_source_chars", True)
        if src.get("kind") == "x_snapshot":
            if (src["id"] != "x-public-snapshot" or "url" in src or "token_env" in src
                    or src["allowed_domains"] != ["x.com"]
                    or src.get("backend") not in ("official_api", "agent_reach")):
                raise ValueError("X snapshots require a named saved read backend, without an API URL")
            if src.get("enabled") and src["backend"] != validate_tracker(c.get("x_tracking"))["backend"]:
                raise ValueError("Enabled X source and tracker backends must match")
            continue
        if src.get("kind") == "local_project":
            from .project_supply import validate_source
            validate_source(src)
            continue
        p = urlsplit(src["url"])
        host = p.hostname or ""
        if (
            p.scheme != "https"
            or p.username
            or p.password
            or p.port not in (None, 443)
            or not any(host == d or host.endswith("." + d) for d in src["allowed_domains"])
        ):
            raise ValueError("Source URL must be HTTPS on its configured allowed domain")
        public_url(src["url"], src["allowed_domains"])
        if src.get("token_env") and (
            src["kind"] != "json" or not re.fullmatch(r"SOURCE_[A-Z0-9_]{1,80}", src["token_env"])
        ):
            raise ValueError("Source credentials must use a dedicated SOURCE_* environment name")
        if not src.get("kind"):
            raise ValueError("Source kind is required")
        if src["kind"] == "json" and (
            not isinstance(src.get("fields"), dict)
            or not {"title", "url", "summary", "published_at"} <= set(src["fields"])
        ):
            raise ValueError("JSON source needs title/url/summary/published_at field mappings")


def require_editorial(c):
    if not c["editorial"]["topics"]:
        raise ValueError("Set editorial.topics before a real run; no subject is fixed by default")
    if c["editorial"]["audience"] == "填写目标受众":
        raise ValueError("Set editorial.audience before a real run")
    if not any(src.get("enabled") for src in c["sources"]):
        raise ValueError("Enable at least one source before a real run")
