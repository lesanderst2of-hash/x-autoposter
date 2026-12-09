"""Verified Standard/global text rates, reviewed 2026-10-11. No automatic model fallback."""

import copy

MINI = {
    "input_usd_per_million": 0.4,
    "cached_input_usd_per_million": 0.1,
    "cache_write_usd_per_million": 0.4,
    "output_usd_per_million": 1.6,
}
MODEL_PROFILES = {
    "gpt-4.1-mini": MINI,
    "gpt-4.1-mini-2025-04-14": MINI,
    "gpt-6.1-sol": {
        "input_usd_per_million": 2.0,
        "cached_input_usd_per_million": 0.1,
        "cache_write_usd_per_million": 2.5,
        "output_usd_per_million": 10.0,
    },
}
SOL_EFFORTS = ("low", "medium", "high", "xhigh", "max")


def select_model(cfg, model):
    """Return explicit model/rates together; leave budgets and editorial choices untouched."""
    if model not in MODEL_PROFILES:
        raise ValueError("Model requires verified prices and interface support")
    result = copy.deepcopy(cfg)
    a = result["ai"]
    a.update(MODEL_PROFILES[model])
    a["model"] = model
    a["service_tier"] = "default"
    a.setdefault("max_input_tokens_bound", 100000)
    if model == "gpt-6.1-sol":
        a["reasoning_effort"] = "low"
        # With no explicit breakpoints, this avoids writing the changing news to cache.
        a["prompt_cache_mode"] = "explicit"
    else:
        a.pop("reasoning_effort", None)
        a.pop("prompt_cache_mode", None)
    return result
