"""Signed, bounded media delivery through one explicitly configured Worker origin.

Nothing is provisioned or enabled implicitly. Upload and delete are single-attempt
mutations; callers authorize/reference-check them and retain unknown receipts.
Public Buffer delivery URLs contain only a per-asset, time-limited read capability.
"""

import hashlib
import hmac
import json
import re
import urllib.error
import urllib.request
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlencode, urlsplit

from .content_media import MediaError, inspect_image
from .security import public_url
from .transport import HTTP
from .util import parse_date


MAX_BYTES = 8_000_000
MAX_URL_SECONDS = 30 * 86400
MAX_RETAIN_SECONDS = 366 * 86400
KEY = re.compile(r"[a-f0-9]{64}\.(png|jpg|webp)\Z")
EMPTY_HASH = hashlib.sha256(b"").hexdigest()
MEDIA_USER_AGENT = "XAutoposterMedia/1.0"


class DeliveryError(MediaError):
    def __init__(self, code, *, unknown=False):
        super().__init__(code)
        self.unknown = unknown


def _time(value):
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise DeliveryError("invalid_time")
    return value.astimezone(UTC)


def _stamp(value):
    return int(_time(value).timestamp())


def private_canonical(method, path, timestamp, nonce, body_hash, mime, retain_until):
    return "\n".join(("central-media-v1", method, path, str(timestamp), nonce, body_hash,
                      mime, str(retain_until)))


def read_canonical(key, expires):
    return "\n".join(("central-media-read-v1", key, str(expires)))


def media_fingerprint(asset):
    """Stable identity excludes expiring capability URLs and transient readback times."""
    if not isinstance(asset, dict):
        raise DeliveryError("invalid_asset")
    keys = ("id", "storage_key", "sha256", "pixel_sha256", "width", "height", "mime_type")
    value = {key: asset.get(key) for key in keys}
    if (not isinstance(value["storage_key"], str) or not KEY.fullmatch(value["storage_key"])
            or value["id"] != "media_" + str(value["sha256"])
            or not re.fullmatch(r"[a-f0-9]{64}", str(value["pixel_sha256"]))
            or value["storage_key"].split(".")[0] != value["sha256"]):
        raise DeliveryError("invalid_asset")
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class MediaHTTP:
    """Use the shared DNS-pinned, redirect-free opener with raw binary requests."""

    def __init__(self, timeout=30):
        self.http = HTTP(timeout=timeout, max_bytes=MAX_BYTES)

    def send(self, method, url, data=None, headers=None):
        public_url(url)
        request = urllib.request.Request(url, data=data, method=method, headers=headers or {})
        request.add_header("User-Agent", MEDIA_USER_AGENT)
        try:
            with self.http.opener.open(request, timeout=self.http.timeout) as response:
                raw = response.read(MAX_BYTES + 1)
                if len(raw) > MAX_BYTES:
                    raise DeliveryError("remote_media_limit")
                return response.status, raw, dict(response.headers)
        except urllib.error.HTTPError as error:
            # Error pages can contain secrets/provider content; never read or echo them.
            return error.code, b"", {}
        except DeliveryError:
            raise
        except (OSError, ValueError):
            raise DeliveryError("media_result_unknown", unknown=method in ("PUT", "DELETE")) from None


class HostedMediaClient:
    def __init__(self, origin, secret, *, enabled=False, transport=None, nonce=None):
        if type(enabled) is not bool:
            raise DeliveryError("invalid_media_configuration")
        try:
            public_url(origin, resolve=False)
            parsed = urlsplit(origin)
            if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
                raise ValueError()
        except (ValueError, TypeError):
            raise DeliveryError("invalid_media_origin") from None
        if (not isinstance(secret, str) or not 32 <= len(secret) <= 512
                or any(ord(ch) < 33 or ord(ch) > 126 for ch in secret)):
            raise DeliveryError("media_credential_missing")
        self.origin = parsed.scheme + "://" + parsed.hostname.lower()
        self._secret, self.enabled = secret.encode(), enabled
        self.transport, self.nonce = transport or MediaHTTP(), nonce or (lambda: uuid.uuid4().hex)

    def _enabled(self):
        if self.enabled is not True:
            raise DeliveryError("media_disabled")

    def _sign(self, value):
        return hmac.new(self._secret, value.encode(), hashlib.sha256).hexdigest()

    @staticmethod
    def _key(asset):
        media_fingerprint(asset)
        return asset["storage_key"]

    def _send(self, method, key, data, mime, retain_until, now):
        self._enabled()
        timestamp, nonce = _stamp(now), self.nonce()
        if not isinstance(nonce, str) or not re.fullmatch(r"[a-f0-9]{32}", nonce):
            raise DeliveryError("invalid_media_nonce")
        path = "/internal/central-media/" + key
        body_hash = hashlib.sha256(data).hexdigest()
        headers = {"X-Media-Timestamp": str(timestamp), "X-Media-Nonce": nonce,
                   "X-Media-Sha256": body_hash,
                   "X-Media-Signature": self._sign(private_canonical(
                       method, path, timestamp, nonce, body_hash, mime, retain_until))}
        if method == "PUT":
            headers.update({"Content-Type": mime, "X-Media-Retain-Until": str(retain_until)})
        try:
            status, raw, _headers = self.transport.send(method, self.origin + path, data, headers)
        except DeliveryError:
            raise
        except Exception:
            raise DeliveryError("media_result_unknown", unknown=True) from None
        if status not in (200, 201):
            raise DeliveryError("media_mutation_rejected" if status < 500 else "media_result_unknown",
                                unknown=status >= 500)
        try:
            result = json.loads(raw)
            if not isinstance(result, dict) or result.get("key") != key:
                raise ValueError()
        except (TypeError, ValueError):
            raise DeliveryError("media_result_unknown", unknown=True) from None
        return result

    def signed_url(self, asset, *, expires_at, now):
        self._enabled()
        key, expiry, current = self._key(asset), _stamp(expires_at), _stamp(now)
        retained = asset.get("hosted_retain_until")
        if (type(retained) is not int or not current < expiry <= current + MAX_URL_SECONDS
                or expiry > retained):
            raise DeliveryError("media_url_expiry_invalid")
        signature = self._sign(read_canonical(key, expiry))
        return self.origin + "/central-media/" + key + "?" + urlencode({"expires": expiry, "signature": signature})

    def upload(self, store, asset, *, expires_at, now):
        self._enabled()
        now, expires_at = _time(now), _time(expires_at)
        expiry = _stamp(expires_at)
        if not 0 < (expires_at - now).total_seconds() <= MAX_RETAIN_SECONDS:
            raise DeliveryError("media_retention_invalid")
        data = store.read(asset, now=now)
        key = self._key(asset)
        result = self._send("PUT", key, data, asset["mime_type"], expiry, now)
        if (result.get("code") != "media_stored" or result.get("sha256") != asset["sha256"]
                or result.get("size_bytes") != len(data) or type(result.get("retain_until")) is not int
                or result["retain_until"] < expiry):
            raise DeliveryError("media_result_unknown", unknown=True)
        hosted = {**asset, "hosted_origin": self.origin, "hosted_retain_until": result["retain_until"],
                  "hosting_status": "uploaded_unverified"}
        read_expiry = min(expires_at, now + timedelta(seconds=MAX_URL_SECONDS))
        hosted["public_url"] = self.signed_url(hosted, expires_at=read_expiry, now=now)
        receipt = self._readback(hosted, now=now)
        return {**hosted, "hosting_status": "verified", "delivery_receipt": receipt}

    def _validated_url(self, asset, now, minimum_expiry):
        url = asset.get("public_url")
        if not isinstance(url, str) or len(url) > 4096:
            raise DeliveryError("media_url_invalid")
        parsed = urlsplit(url)
        key = self._key(asset)
        values = parse_qs(parsed.query, keep_blank_values=True)
        if (parsed.scheme + "://" + parsed.netloc != self.origin
                or parsed.path != "/central-media/" + key or parsed.fragment
                or set(values) != {"expires", "signature"}
                or any(len(value) != 1 for value in values.values())
                or not re.fullmatch(r"[1-9][0-9]{0,11}", values["expires"][0])
                or not re.fullmatch(r"[a-f0-9]{64}", values["signature"][0])):
            raise DeliveryError("media_url_invalid")
        expiry = int(values["expires"][0])
        if (expiry < minimum_expiry or expiry <= _stamp(now)
                or expiry > _stamp(now) + MAX_URL_SECONDS
                or type(asset.get("hosted_retain_until")) is not int or expiry > asset["hosted_retain_until"]
                or not hmac.compare_digest(values["signature"][0], self._sign(read_canonical(key, expiry)))):
            raise DeliveryError("media_url_expiry_invalid")
        return url, expiry

    def _readback(self, asset, *, now, minimum_expiry=None):
        url, expiry = self._validated_url(asset, now, minimum_expiry or _stamp(now) + 1)
        try:
            status, data, headers = self.transport.send("GET", url, None, {"Cache-Control": "no-cache"})
        except Exception:
            raise DeliveryError("media_readback_unconfirmed") from None
        if status != 200 or not isinstance(data, bytes) or len(data) > MAX_BYTES or not isinstance(headers, dict):
            raise DeliveryError("media_readback_unconfirmed")
        lower = {key.lower(): value for key, value in headers.items()}
        try:
            info = inspect_image(data, lower.get("content-type", "").split(";")[0])
        except MediaError:
            raise DeliveryError("remote_media_invalid") from None
        for key in ("sha256", "pixel_sha256", "width", "height", "mime_type", "size_bytes"):
            if asset.get(key) != info[key]:
                raise DeliveryError("remote_media_hash_mismatch")
        return {"fingerprint": media_fingerprint(asset), "sha256": info["sha256"],
                "pixel_sha256": info["pixel_sha256"], "verified_at": _time(now).isoformat(),
                "url_expires_at": datetime.fromtimestamp(expiry, UTC).isoformat(),
                "remote_pixels_verified": True}

    def verify(self, store, asset, *, scheduled_for, now, min_valid_after_seconds=3600):
        self._enabled()
        now, scheduled_for = _time(now), _time(scheduled_for)
        if type(min_valid_after_seconds) is not int or not 60 <= min_valid_after_seconds <= 7 * 86400:
            raise DeliveryError("invalid_media_configuration")
        if asset.get("hosting_status") != "verified" or asset.get("hosted_origin") != self.origin:
            raise DeliveryError("media_hosting_unverified")
        store.verify(asset, now=now)
        expiry = parse_date(asset.get("expires_at"))
        minimum = max(_stamp(now) + 60, _stamp(scheduled_for) + min_valid_after_seconds)
        if expiry is not None and _stamp(expiry) < minimum:
            raise DeliveryError("asset_expired")
        receipt = self._readback(asset, now=now, minimum_expiry=minimum)
        return {"fingerprint": media_fingerprint(asset), "delivery_receipt": receipt,
                "buffer_asset": {"image": {"url": asset["public_url"]}}}

    def delete(self, asset, *, is_referenced, now):
        self._enabled()
        if not callable(is_referenced) or is_referenced(asset.get("id")) is not False:
            raise DeliveryError("asset_in_use")
        result = self._send("DELETE", self._key(asset), b"", "", "", _time(now))
        if result.get("code") != "media_deleted":
            raise DeliveryError("media_result_unknown", unknown=True)
        return {"deleted": True, "asset_id": asset["id"], "verified_at": _time(now).isoformat()}
