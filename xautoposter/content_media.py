"""Bounded decoded media, immutable storage and explicit draft-version approval.

Storage metadata is safe for JSON; original image bytes are never embedded in it.
This module does not upload publicly, infer visual meaning, or approve its own image.
The owner/vision-review result must explicitly bind to the decoded asset and draft.
"""

import hashlib
import io
import os
import re
import stat
import warnings
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from PIL import Image, UnidentifiedImageError

from .security import public_url
from .util import parse_date


FORMATS = {"PNG": ("image/png", "png"), "JPEG": ("image/jpeg", "jpg"),
           "WEBP": ("image/webp", "webp")}
IMAGE_DEPENDENCY = re.compile(r"见图|如图|图中|配图可见|上图|下图|看图|pictured|as shown|see (?:the )?(?:image|picture|photo)", re.I)


class MediaError(Exception):
    def __init__(self, code):
        super().__init__("Media asset is not ready")
        self.code = code


def _now(value=None):
    value = value or datetime.now(UTC)
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise MediaError("invalid_time")
    return value.astimezone(UTC)


def inspect_image(data, mime_type=None, *, max_bytes=8_000_000, max_pixels=20_000_000,
                  min_dimension=1, max_dimension=8192):
    """Verify container integrity, fully decode pixels, and hash both file and pixels."""
    if (not isinstance(data, bytes) or not data or len(data) > max_bytes
            or type(max_pixels) is not int or not 1 <= max_pixels <= 40_000_000):
        raise MediaError("image_size_limit")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as image:
                fmt, size = image.format, image.size
                if fmt not in FORMATS or getattr(image, "n_frames", 1) != 1:
                    raise MediaError("unsupported_image")
                width, height = size
                if (not min_dimension <= width <= max_dimension
                        or not min_dimension <= height <= max_dimension or width * height > max_pixels):
                    raise MediaError("image_dimensions_limit")
                if mime_type is not None and FORMATS[fmt][0] != mime_type:
                    raise MediaError("image_mime_mismatch")
                image.verify()
            # verify() intentionally invalidates its object; reopen and actually decode.
            with Image.open(io.BytesIO(data)) as image:
                image.load()
                pixels = image.convert("RGBA").tobytes()
    except MediaError:
        raise
    except (ValueError, OSError, SyntaxError, UnidentifiedImageError, Image.DecompressionBombError,
            Image.DecompressionBombWarning):
        raise MediaError("image_decode_failed") from None
    return {"sha256": hashlib.sha256(data).hexdigest(), "pixel_sha256": hashlib.sha256(pixels).hexdigest(),
            "width": width, "height": height, "format": fmt, "mime_type": FORMATS[fmt][0],
            "extension": FORMATS[fmt][1], "size_bytes": len(data), "pixels_verified": True}


def _identity(value, *, maximum=256):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise MediaError("invalid_asset")
    if any(ord(ch) < 32 for ch in value):
        raise MediaError("invalid_asset")
    return value


class LocalMediaStore:
    def __init__(self, root, public_base_url=None):
        root = Path(root)
        if not root.is_absolute() or any(path.is_symlink() for path in (root, *root.parents)):
            raise MediaError("unsafe_storage_path")
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if root.resolve() != root or not root.is_dir():
            raise MediaError("unsafe_storage_path")
        self.root = root
        self.public_base_url = None
        if public_base_url is not None:
            try:
                public_url(public_base_url, resolve=False)
            except ValueError:
                raise MediaError("invalid_public_storage_url") from None
            parts = urlsplit(public_base_url)
            if parts.query or parts.fragment:
                raise MediaError("invalid_public_storage_url")
            self.public_base_url = public_base_url.rstrip("/")

    def _path(self, key):
        if not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{64}\.(png|jpg|webp)", key):
            raise MediaError("invalid_asset")
        path = self.root / key
        if path.is_symlink() or path.parent != self.root:
            raise MediaError("unsafe_storage_path")
        return path

    def put(self, data, *, mime_type=None, source, rights_basis, now=None, expires_at=None):
        if source not in ("gemini_generated", "owner_upload", "licensed_source"):
            raise MediaError("invalid_asset_source")
        rights_basis = _identity(rights_basis, maximum=2000)
        now = _now(now)
        expires = parse_date(expires_at) if isinstance(expires_at, str) else expires_at
        if expires_at is not None and (expires is None or _now(expires) <= now):
            raise MediaError("asset_expired")
        info = inspect_image(data, mime_type)
        key = info["sha256"] + "." + info["extension"]
        path = self._path(key)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(path, flags, 0o600)
        except FileExistsError:
            existing = self._read_key(key)
            if existing != data:
                raise MediaError("asset_hash_mismatch") from None
        else:
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
            except BaseException:
                path.unlink(missing_ok=True)
                raise
        return {"id": "media_" + info["sha256"], "storage_key": key, **info,
                "source": source, "rights_basis": rights_basis,
                "illustration": source == "gemini_generated", "created_at": now.isoformat(),
                "expires_at": expires.astimezone(UTC).isoformat() if expires is not None else None,
                "public_url": self.public_base_url + "/" + key if self.public_base_url else None,
                "visual_review_status": "pending"}

    def _read_key(self, key):
        path = self._path(key)
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd, "rb") as handle:
                details = os.fstat(handle.fileno())
                if not stat.S_ISREG(details.st_mode) or details.st_size > 8_000_000:
                    raise MediaError("invalid_asset_file")
                data = handle.read(8_000_001)
        except (FileNotFoundError, OSError):
            raise MediaError("asset_unreadable") from None
        return data

    def verify(self, asset, *, now=None, require_public_url=False):
        now = _now(now)
        if not isinstance(asset, dict):
            raise MediaError("invalid_asset")
        data = self._read_key(asset.get("storage_key"))
        return self._verify_data(data, asset, now=now, require_public_url=require_public_url)

    def _verify_data(self, data, asset, *, now, require_public_url=False):
        info = inspect_image(data, asset.get("mime_type"))
        for key in ("sha256", "pixel_sha256", "width", "height", "format", "size_bytes"):
            if asset.get(key) != info[key]:
                raise MediaError("asset_hash_mismatch")
        if (asset.get("id") != "media_" + info["sha256"]
                or asset.get("storage_key") != info["sha256"] + "." + info["extension"]):
            raise MediaError("invalid_asset")
        expiry = asset.get("expires_at")
        if expiry is not None and (parse_date(expiry) is None or parse_date(expiry) <= now):
            raise MediaError("asset_expired")
        expected_url = (self.public_base_url + "/" + asset["storage_key"]
                        if self.public_base_url else None)
        if require_public_url and (not expected_url or asset.get("public_url") != expected_url):
            raise MediaError("asset_not_hosted")
        return info

    def read(self, asset, *, now=None):
        if not isinstance(asset, dict):
            raise MediaError("invalid_asset")
        # Return the exact bytes checked here, not a second read after verification.
        data = self._read_key(asset.get("storage_key"))
        self._verify_data(data, asset, now=_now(now))
        return data

    def delete(self, asset, *, is_referenced):
        if (not isinstance(asset, dict) or not callable(is_referenced)
                or is_referenced(asset.get("id")) is not False):
            raise MediaError("asset_in_use")
        self.verify(asset)
        self._path(asset["storage_key"]).unlink()


def bind_media(asset, *, draft_id, draft_version, evidence_hash, reviewed_by,
               semantic_approved, now=None):
    """Record explicit review, never infer semantic approval from bytes or model metadata."""
    if (not isinstance(asset, dict) or asset.get("pixels_verified") is not True
            or not re.fullmatch(r"[a-f0-9]{64}", str(asset.get("sha256", "")))
            or not re.fullmatch(r"[a-f0-9]{64}", str(asset.get("pixel_sha256", "")))
            or asset.get("id") != "media_" + asset.get("sha256", "")
            or type(draft_version) is not int or draft_version < 1
            or not re.fullmatch(r"[a-f0-9]{64}", str(evidence_hash))
            or type(semantic_approved) is not bool):
        raise MediaError("invalid_binding")
    return {"asset_id": asset["id"], "sha256": asset["sha256"],
            "pixel_sha256": asset["pixel_sha256"], "draft_id": _identity(draft_id),
            "draft_version": draft_version, "evidence_hash": evidence_hash,
            "reviewed_by": _identity(reviewed_by), "semantic_approved": semantic_approved,
            "reviewed_at": _now(now).isoformat()}


def prepare_media(store, policy, body, *, asset=None, binding=None, draft_id,
                  draft_version, evidence_hash, fallback_approved=False, now=None,
                  require_public_url=True):
    """Determine readiness; optional fallback is an explicitly reviewed new revision."""
    if policy not in ("none", "optional", "required") or not isinstance(body, str):
        raise MediaError("invalid_media_policy")
    if policy == "none":
        if asset is not None or binding is not None or IMAGE_DEPENDENCY.search(body):
            return {"ready": False, "reason": "text_depends_on_image", "asset_ids": []}
        return {"ready": True, "reason": "text_only", "asset_ids": []}
    reason = "image_missing"
    if asset is not None:
        try:
            store.verify(asset, now=now, require_public_url=require_public_url)
            if (not isinstance(binding, dict) or binding.get("asset_id") != asset["id"]
                    or binding.get("sha256") != asset["sha256"]
                    or binding.get("pixel_sha256") != asset["pixel_sha256"]
                    or binding.get("draft_id") != draft_id or binding.get("draft_version") != draft_version
                    or binding.get("evidence_hash") != evidence_hash
                    or binding.get("semantic_approved") is not True):
                raise MediaError("image_review_required")
            return {"ready": True, "reason": "image_ready", "asset_ids": [asset["id"]],
                    "sha256": asset["sha256"], "public_url": asset.get("public_url")}
        except MediaError as error:
            reason = error.code
    if policy == "required":
        return {"ready": False, "reason": reason, "asset_ids": []}
    if IMAGE_DEPENDENCY.search(body):
        return {"ready": False, "reason": "text_depends_on_image", "asset_ids": []}
    return {"ready": fallback_approved is True, "reason": "optional_image_fallback",
            "image_failure_reason": reason, "asset_ids": [], "requires_new_revision": True,
            "requires_owner_approval": fallback_approved is not True}
