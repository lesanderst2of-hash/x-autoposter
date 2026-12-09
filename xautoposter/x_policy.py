"""Pure effective-policy normalization; no readers, database or publisher imports."""

import copy


def collection_only_profile(cfg):
    """An explicit in-memory cloud collection profile, never a saved opt-in.

    The dedicated CLI still requires its live-read and exact runtime gates.
    Publishing sources stay disabled in this copy; model, budget, editorial and
    scheduling values are copied without modification. The input is untouched.
    """
    result = copy.deepcopy(cfg)
    tracking = result.get("x_tracking")
    if tracking is None:
        tracking = result["x_tracking"] = {}
    if not isinstance(tracking, dict):
        raise ValueError("Invalid collection-only profile configuration")
    tracking.update(enabled=True, backend="agent_reach")
    for source in result.get("sources", []):
        if source.get("kind") == "x_snapshot":
            source["enabled"] = False
    return result


def effective_policy_config(cfg):
    """Retain legacy approval identity when new optional capabilities are off.

    Existing values/default omissions are retained byte-for-byte. Enabled X
    snapshots and a selected Agent Reach backend remain in the approval policy.
    Inactive reader settings cannot invalidate RSS/official-v1 approvals.
    """
    result = copy.deepcopy(cfg)
    result["sources"] = [src for src in result.get("sources", [])
                         if not (src.get("kind") == "x_snapshot" and src.get("enabled") is not True)]
    tracking = result.get("x_tracking")
    if isinstance(tracking, dict) and tracking.get("backend", "official_api") == "official_api":
        tracking.pop("backend", None)
        tracking.pop("agent_reach", None)
    return result
