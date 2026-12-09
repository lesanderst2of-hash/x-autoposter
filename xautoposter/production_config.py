"""Explicit cloud publishing configuration; no account, reader or API calls.

The base settings remain suitable for local offline use. Only the production
workflow consumes the committed manifest and writes a separate runner-local
configuration. All original safety gates remain in the ordinary pipeline.
"""

import argparse
import copy
import json
from pathlib import Path

from .config import load, validate
from .security import atomic_write


SOURCE_ID = "x-public-snapshot"


def build_production_config(base, profile):
    """Apply only the three approved X snapshot switches to a deep copy."""
    if (not isinstance(profile, dict)
            or set(profile) != {"version", "x_snapshot_publishing"}
            or type(profile["version"]) is not int or profile["version"] != 1
            or type(profile["x_snapshot_publishing"]) is not bool):
        raise ValueError("Invalid production profile")
    result = copy.deepcopy(base)
    validate(result)
    if not profile["x_snapshot_publishing"]:
        return result
    sources = [source for source in result["sources"] if source.get("id") == SOURCE_ID]
    if (len(sources) != 1 or sources[0].get("kind") != "x_snapshot"
            or sources[0].get("backend") != "agent_reach"
            or not isinstance(result.get("x_tracking"), dict)):
        raise ValueError("Configured Agent Reach snapshot source required")
    result["x_tracking"].update(enabled=True, backend="agent_reach")
    sources[0]["enabled"] = True
    validate(result)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description="Build approved cloud configuration without network access")
    parser.add_argument("--base", default="config/settings.json")
    parser.add_argument("--profile", default="config/production-profile.json")
    parser.add_argument("--output", required=True)
    args = parser.parse_args(argv)
    try:
        base, manifest, destination = Path(args.base), Path(args.profile), Path(args.output)
        if destination.resolve() in {base.resolve(), manifest.resolve()}:
            raise ValueError("Input files must not be overwritten")
        profile = json.loads(manifest.read_text(encoding="utf-8"))
        cfg = build_production_config(load(base), profile)
        atomic_write(destination, json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
        print(json.dumps({
            "status": "production_config_ready",
            "x_snapshot_publishing": profile["x_snapshot_publishing"],
            "x_tracking_enabled": cfg.get("x_tracking", {}).get("enabled") is True,
            "agent_reach_backend": cfg.get("x_tracking", {}).get("backend") == "agent_reach",
            "x_snapshot_source_enabled": any(source.get("id") == SOURCE_ID and source.get("enabled") is True
                                             for source in cfg["sources"]),
            "network_calls": 0,
        }))
        return 0
    except (OSError, ValueError, TypeError, KeyError):
        # Do not expose file paths, malformed source text or configuration values.
        print(json.dumps({"status": "production_config_invalid", "network_calls": 0}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
