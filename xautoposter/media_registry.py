"""Offline owner-media registration: prepare a reviewed patch, never upload/apply it."""

import argparse
import hashlib
import json
import os
import stat
from pathlib import Path

from .media import (MAX_GIF_BYTES, MAX_IMAGE_BYTES, MAX_VIDEO_BYTES,
                    _url, validate_source_media_permissions)
from .util import parse_date


def _file_kind(path, header):
    extension = path.suffix.lower()
    if extension in {".png"} and header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image"
    if extension in {".jpg", ".jpeg"} and header.startswith(b"\xff\xd8\xff"):
        return "image"
    if extension == ".webp" and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return "image"
    if extension == ".gif" and header[:6] in {b"GIF87a", b"GIF89a"}:
        return "gif"
    if extension in {".mp4", ".mov"} and header[4:8] == b"ftyp":
        return "video"
    raise ValueError("asset_type_not_supported")


def prepare_registration(recipe, *, base_dir):
    """Require the owner declaration and inspect one local file; no remote I/O."""
    required = {"version", "asset_file", "source_url", "basis", "reference",
                "attested_for_x_attachment"}
    optional = {"media_url", "alt_text", "expires_at", "duration_seconds", "evidence_url"}
    if (not isinstance(recipe, dict) or not required <= recipe.keys()
            or set(recipe) - required - optional
            or type(recipe["version"]) is not int or recipe["version"] != 1
            or recipe["attested_for_x_attachment"] is not True
            or not isinstance(recipe["basis"], str) or recipe["basis"] not in {"owned", "permission"}
            or not _url(recipe["source_url"])
            or not isinstance(recipe["asset_file"], str) or not recipe["asset_file"].strip()):
        raise ValueError("invalid_owner_media_registration")
    path = Path(base_dir) / recipe["asset_file"]
    # Avoid following a replaced link or reading special devices. The resolved
    # parent may be macOS's normal /var -> /private/var path alias.
    if path.is_symlink() or not path.is_file():
        raise ValueError("asset_must_be_regular_local_file")
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(descriptor, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("asset_must_be_regular_local_file")
        kind = _file_kind(path, stream.read(32))
        limit = {"image": MAX_IMAGE_BYTES, "gif": MAX_GIF_BYTES, "video": MAX_VIDEO_BYTES}[kind]
        if not 0 < before.st_size <= limit:
            raise ValueError("asset_exceeds_platform_limit")
        stream.seek(0)
        digest = hashlib.sha256()
        consumed = 0
        while chunk := stream.read(65536):
            consumed += len(chunk)
            if consumed > limit:
                raise ValueError("asset_changed_during_registration")
            digest.update(chunk)
        after = os.fstat(stream.fileno())
        if ((before.st_size, before.st_mtime_ns, before.st_ino)
                != (after.st_size, after.st_mtime_ns, after.st_ino)
                or consumed != before.st_size):
            raise ValueError("asset_changed_during_registration")
    metadata = {"type": kind, "size_bytes": consumed, "content_sha256": digest.hexdigest()}
    for key in ("alt_text", "duration_seconds"):
        if key in recipe:
            metadata[key] = recipe[key]
    if kind == "video" and "duration_seconds" not in metadata:
        raise ValueError("video_duration_required_for_owner_review")
    permission = {"source_url": recipe["source_url"], "media_url": recipe.get("media_url"),
                  "scope": "x_attachment", "basis": recipe["basis"],
                  "reference": recipe["reference"], "presentation": "attachment", "asset": metadata}
    for key in ("expires_at", "evidence_url"):
        if key in recipe:
            permission[key] = recipe[key]
    if "expires_at" in permission and parse_date(permission["expires_at"]) is None:
        raise ValueError("invalid_permission_expiration")
    if permission["media_url"]:
        [permission] = validate_source_media_permissions([permission])
        ready = True
    else:
        # Validate the complete attestation even when hosting has not been
        # supplied. The placeholder is validation-only and is NEVER exported.
        suffix = {"image": ".png", "gif": ".gif", "video": ".mp4"}[kind]
        validate_source_media_permissions([{**permission, "media_url": "https://example.invalid/validation" + suffix}])
        ready = False
    return {
        "version": 1,
        "status": "ready_for_config_review" if ready else "awaiting_hosted_url",
        "asset": metadata,
        "source_url": recipe["source_url"],
        "config_patch": {"editorial": {"source_media_permissions": [permission] if ready else []}},
        "checks": {"owner_attestation": True, "local_file_checked": True,
                   "hosted_bytes_verified": False, "legal_rights_verified_by_system": False,
                   "upload_performed": False, "production_config_modified": False},
        "next_step": "Review and merge only this exact registry entry; preserve existing settings."
        if ready else "Supply a public URL on existing approved hosting, then prepare again. Nothing was uploaded.",
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="仅离线核对自有/明确授权素材，生成待审配置补丁；不上传、不部署。")
    parser.add_argument("--input", required=True, help="素材登记 JSON；attested_for_x_attachment 需由所有者确认")
    parser.add_argument("--output", required=True, help="新输出文件（不覆盖已有文件）")
    args = parser.parse_args(argv)
    try:
        source = Path(args.input)
        if source.stat().st_size > 64 * 1024:
            raise ValueError("registration_input_too_large")
        recipe = json.loads(source.read_text(encoding="utf-8"))
        prepared = prepare_registration(recipe, base_dir=source.resolve().parent)
        # Exclusive output prevents accidental settings overwrite. The result is
        # a patch, not a complete usable configuration, and never gets applied.
        descriptor = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            json.dump(prepared, output, ensure_ascii=False, indent=2)
            output.write("\n")
    except (OSError, ValueError, TypeError, KeyError):
        parser.exit(2, "登记未完成：请核对本地文件、完整授权声明、有效公开地址和新输出路径。没有上传或修改生产配置。\n")
    print(json.dumps({"status": prepared["status"], "uploaded": False, "production_changed": False}))
    return 0


if __name__ == "__main__":
    main()
