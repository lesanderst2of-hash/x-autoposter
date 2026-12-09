"""Explicit offline source expansion; preserve operator choices and all budgets."""

import copy
import json
from pathlib import Path

from .config import load, validate
from .security import atomic_write, local_file_lock

CATALOG_KEYS = {"catalog_version", "sources"}
SOURCE_KEYS = {
    "id",
    "kind",
    "enabled",
    "url",
    "allowed_domains",
    "publisher",
    "trust",
    "primary",
    "note",
}


def read_catalog(path, cfg):
    path = Path(path)
    if path.is_symlink() or path.parent.is_symlink() or path.stat().st_size > 40000:
        raise ValueError("Source catalog path invalid")
    catalog = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(catalog, dict)
        or set(catalog) != CATALOG_KEYS
        or type(catalog["catalog_version"]) is not int
        or catalog["catalog_version"] != 1
        or not isinstance(catalog["sources"], list)
        or not 1 <= len(catalog["sources"]) <= 8
    ):
        raise ValueError("Source catalog invalid")
    for source in catalog["sources"]:
        if (
            not isinstance(source, dict)
            or set(source) != SOURCE_KEYS
            or source["kind"] != "rss"
            or source["enabled"] is not True
            or source["primary"] is not True
            or not isinstance(source["publisher"], str)
            or not isinstance(source["note"], str)
        ):
            raise ValueError("Only public primary RSS catalog sources supported")
    validate({**cfg, "sources": catalog["sources"]})
    return catalog["sources"]


def expand(root, *, check_only=False):
    root = Path(root).absolute()
    path, catalog_path = root / "config/settings.json", root / "config/sources.expansion.json"
    for item in (
        root,
        *root.parents,
        path,
        path.parent,
        catalog_path,
        root / "reports",
        root / "config/before-source-expansion.json",
        root / "reports/source-expansion.json",
    ):
        if item.is_symlink():
            raise ValueError("Linked project path rejected")
    with local_file_lock(str(path) + ".console.lock") as acquired:
        if not acquired:
            raise ValueError("Configuration busy; close console first")
        cfg = load(path)
        catalog = read_catalog(catalog_path, cfg)
        existing = {s["id"] for s in cfg["sources"]}
        added = [copy.deepcopy(s) for s in catalog if s["id"] not in existing]
        updated = {**cfg, "sources": cfg["sources"] + added}
        validate(updated)  # Includes unique IDs and total-source cap before any write.
        result = {
            "status": "checked" if check_only else "expanded" if added else "already_present",
            "added_sources": [s["id"] for s in added],
            "existing_catalog_ids_preserved": [s["id"] for s in catalog if s["id"] in existing],
            "enabled_sources_after": sum(s.get("enabled", False) for s in updated["sources"]),
            "max_age_hours": cfg["collection"]["max_age_hours"],
            "ai_calls": 0,
            "buffer_calls": 0,
            "credentials_read": False,
            "budgets_changed": False,
            "automation_enabled_by_this_operation": False,
            "automation_settings_changed": False,
            "configuration_changed": bool(added) and not check_only,
        }
        if added and not check_only:
            # A fixed, private rollback copy; no credentials/ledgers are opened.
            atomic_write(
                root / "config/before-source-expansion.json", path.read_text(encoding="utf-8")
            )
            atomic_write(path, json.dumps(updated, ensure_ascii=False, indent=2) + "\n")
        return result
