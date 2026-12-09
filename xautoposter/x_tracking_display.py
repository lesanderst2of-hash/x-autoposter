"""Export only non-secret, version-bound display settings; never enables reads."""

import argparse
import json
from pathlib import Path
from .config import load
from .x_trends import validate_tracker


def display_settings(cfg):
    settings = validate_tracker(cfg.get("x_tracking"))
    if not settings["enabled"]:
        return {"enabled": False}
    if settings["backend"] == "agent_reach":
        from .x_cli_tracking import _fingerprints
    else:
        from .x_trends import _fingerprints
    scope_hash, fingerprint = _fingerprints(settings)
    return {
        "enabled": True,
        "backend": settings["backend"],
        "scope": settings["scope"],
        "scope_hash": scope_hash,
        "config_fingerprint": fingerprint,
        "max_snapshot_age_hours": settings["max_snapshot_age_hours"],
        "lookback_hours": settings["lookback_hours"],
        "minimum_sample_minutes": settings["minimum_sample_minutes"],
        "max_requests": settings["agent_reach"]["max_requests"],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument(
        "--collection-only",
        action="store_true",
        help="Bind the existing dedicated Agent Reach collection profile; no runtime switches change",
    )
    args = parser.parse_args()
    cfg = load(args.settings)
    if args.collection_only:
        from .x_policy import collection_only_profile

        cfg = collection_only_profile(cfg)
    value = display_settings(cfg)
    with Path(args.output).open("x", encoding="utf-8") as file:
        file.write(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    main()
