"""Bounded, operator-authorized source attachments without downloads or AI calls.

Attachment metadata is optional. An unusable file is skipped while the original
article/post remains eligible. Attribution alone never grants re-upload rights.
"""

import copy
import hashlib
import json
import math
import re
from html.parser import HTMLParser
from urllib.parse import parse_qsl, unquote, urljoin, urlsplit

from .editorial import blocked, unsupported_trend_claim
from .security import public_url, sensitive
from .util import now_utc, parse_date

MAX_SOURCE_MEDIA = 12
MAX_MEDIA_INPUTS = 24
MAX_MEDIA_PERMISSIONS = 200
MEDIA_RIGHTS_BASES = {"owned", "permission", "license", "public_domain"}
IMAGE_TYPES = {"image/jpeg", "image/jpg", "image/png", "image/webp"}
VIDEO_TYPES = {"video/mp4", "video/quicktime"}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
VIDEO_EXTENSIONS = {".mp4", ".mov"}
CONTROL = re.compile(r"[\x00-\x1f\x7f]")
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_GIF_BYTES = 15 * 1024 * 1024
MAX_VIDEO_BYTES = 512 * 1024 * 1024
MAX_VIDEO_SECONDS = 140


def _url(value, base=None):
    if not isinstance(value, str) or not value or len(value) > 4096:
        return None
    try:
        value = urljoin(base, value) if base else value
        host = public_url(value, resolve=False)
        if (host in {"localhost", "metadata.google.internal"}
                or host.endswith((".localhost", ".local", ".internal", ".lan", ".home"))
                or re.fullmatch(r"[0-9.]+", host) and len(host.split(".")) != 4):
            return None
        # Decimal/octal IPv4 spellings can be interpreted differently by an HTTP
        # client. Ordinary public IP literals have already passed public_url.
        if re.fullmatch(r"[0-9.]+", host) and any(len(part) > 1 and part.startswith("0") for part in host.split(".")):
            return None
        parts = urlsplit(value)
        if parts.fragment or any(key.casefold() in {
                "x-amz-credential", "x-amz-security-token", "x-amz-signature",
                "x-goog-credential", "x-goog-signature"} for key, _ in parse_qsl(parts.query)):
            return None
        return value
    except (ValueError, TypeError, UnicodeError):
        return None


def _asset_url(value, origin):
    """Exclude known page links while allowing declared, extensionless files."""
    asset = _url(value, origin)
    if asset is None:
        return None
    parts, source = urlsplit(asset), urlsplit(origin)
    if any(parts.hostname == host or parts.hostname.endswith("." + host)
           for host in ("x.com", "twitter.com", "t.co")):
        return None
    # Host spelling and the default HTTPS port do not make the article itself
    # a different resource. This rule applies only to files, never attribution.
    if ((parts.hostname, parts.port or 443, parts.path or "/", parts.query)
            == (source.hostname, source.port or 443, source.path or "/", source.query)):
        return None
    return asset


def validate_source_media_permissions(values):
    """Validate explicit operator attestations; never infer a license from a URL.

    Each entry binds one exact source and asset to X attachment use. ``reference``
    identifies the operator's checked permission/ownership record; a license or
    public-domain attestation also needs a public evidence URL. The operator is
    responsible for verifying the actual terms and this use, including promotion.
    Remote source metadata and model output are never accepted as this registry.
    """
    error = "Invalid operator source media permission"
    if not isinstance(values, list) or len(values) > MAX_MEDIA_PERMISSIONS:
        raise ValueError(error)
    required = {"source_url", "media_url", "scope", "basis", "reference"}
    output, seen = [], set()
    for value in values:
        if (not isinstance(value, dict) or not required <= value.keys()
                or set(value) - required - {"evidence_url", "presentation", "asset", "expires_at"}
                or value.get("scope") != "x_attachment"
                or not isinstance(value.get("basis"), str)
                or value["basis"] not in MEDIA_RIGHTS_BASES):
            raise ValueError(error)
        origin = _url(value.get("source_url"))
        asset = _asset_url(value.get("media_url"), origin) if origin else None
        reference = value.get("reference")
        evidence = _url(value.get("evidence_url")) if "evidence_url" in value else None
        if (not origin or not asset or asset != value["media_url"]
                or not isinstance(reference, str) or not 1 <= len(reference.strip()) <= 200
                or CONTROL.search(reference) or sensitive(reference)
                or "evidence_url" in value and not evidence
                or value["basis"] in {"license", "public_domain"} and not evidence
                or (origin, asset) in seen):
            raise ValueError(error)
        if ("presentation" in value and (value["presentation"] != "attachment"
                                        or value["basis"] not in {"owned", "permission"})
                or "asset" in value and value.get("presentation") != "attachment"
                or "expires_at" in value and (not isinstance(value["expires_at"], str)
                                              or parse_date(value["expires_at"]) is None)):
            raise ValueError(error)
        if "asset" in value:
            metadata = value["asset"]
            allowed = {"type", "size_bytes", "width", "height", "duration_seconds",
                       "alt_text", "content_sha256"}
            if (not isinstance(metadata, dict) or set(metadata) - allowed
                    or not isinstance(metadata.get("type"), str)
                    or metadata["type"] not in {"image", "gif", "video"}
                    or not isinstance(metadata.get("content_sha256"), str)
                    or not re.fullmatch(r"[a-f0-9]{64}", metadata["content_sha256"])
                    or type(metadata.get("size_bytes")) is not int or metadata["size_bytes"] <= 0):
                raise ValueError(error)
            normalized = normalize_media([{**metadata, "url": asset}], origin)
            expected = {key: val for key, val in metadata.items() if key != "content_sha256"}
            if (len(normalized) != 1 or any(normalized[0].get(key) != val
                                            for key, val in expected.items())
                    or not _fits(normalized[0])):
                raise ValueError(error)
        output.append({**value, "reference": reference.strip()})
        seen.add((origin, asset))
    return output


def _authorized_media(items, permissions):
    """Add auditable rights only after matching the trusted operator registry."""
    output = []
    for item in items:
        permission = permissions.get((item["source_url"], item["url"]))
        if permission is None:
            continue
        rights = {"verified_by": "operator_config", **permission}
        output.append({**item, "rights": rights})
    return output


def _number(value):
    if isinstance(value, str) and len(value) <= 32:
        try:
            value = float(value)
        except ValueError:
            return None
    try:
        return value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None
    except OverflowError:
        return None


def _format(url):
    parts = urlsplit(url)
    path = unquote(parts.path).lower()
    # X images often use a format query rather than an extension; older image
    # URLs sometimes append :large or :orig to the filename.
    suffix = re.search(r"(\.[a-z0-9]{1,8})(?::(?:small|medium|large|orig))?$", path)
    if suffix:
        return suffix.group(1)
    query = dict(parse_qsl(parts.query))
    value = query.get("format", "").lower()
    return "." + value if value else ""


def _kind(item, url):
    declared = str(item.get("type", item.get("medium", ""))).lower()
    mime = str(item.get("content_type", item.get("mime_type", item.get("mimeType", "")))).split(";", 1)[0].lower()
    if not mime and "/" in declared:
        mime = declared
    extension = _format(url)
    if mime and mime not in IMAGE_TYPES | VIDEO_TYPES | {"image/gif", "application/octet-stream"}:
        return None
    if extension and extension not in IMAGE_EXTENSIONS | VIDEO_EXTENSIONS | {".gif"}:
        return None
    if extension in VIDEO_EXTENSIONS or mime in VIDEO_TYPES:
        return "video"
    if extension == ".gif" or mime == "image/gif":
        return "gif"
    if extension in IMAGE_EXTENSIONS or mime in IMAGE_TYPES:
        return "image"
    return {"image": "image", "photo": "image", "video": "video", "gif": "gif",
            "animated_gif": "video"}.get(declared)


def normalize_media(items, source_url=None):
    """Return safe, idempotent metadata; source_url supplies original attribution.

    With no source_url argument, each saved item must retain its own source_url.
    No missing dimension, duration, byte size or alt text is a rejection reason.
    Supplied ``rights`` fields are deliberately ignored: source self-attestation
    must not become authority. Attachment selection rechecks the operator registry.
    """
    if not isinstance(items, list):
        return []
    source = _url(source_url) if source_url is not None else None
    if source_url is not None and source is None:
        return []
    output, seen = [], set()
    for item in items[:MAX_MEDIA_INPUTS]:
        if not isinstance(item, dict):
            continue
        origin = source or _url(item.get("source_url"))
        if origin is None:
            continue
        asset = _asset_url(item.get("url") or item.get("media_url_https") or item.get("media_url"), origin)
        if asset is None or asset in seen or not (kind := _kind(item, asset)):
            continue
        row = {"type": kind, "url": asset, "source_url": origin}
        if kind == "video" and (item.get("type") == "animated_gif" or item.get("animated") is True):
            row["animated"] = True
        for dimension in ("width", "height"):
            value = _number(item.get(dimension))
            if value is not None and 1 <= value <= 32768 and (type(value) is int or value.is_integer()):
                row[dimension] = int(value)
        preview = _asset_url(item.get("thumbnail_url") or item.get("preview_image_url"), origin)
        if preview and _kind({"type": "image"}, preview) == "image":
            row["thumbnail_url"] = preview
        alt = item.get("alt_text", item.get("ext_alt_text", item.get("alt")))
        if isinstance(alt, str) and not sensitive(alt):
            alt = CONTROL.sub(" ", alt).strip()[:1000]
            if alt:
                row["alt_text"] = alt
        duration = _number(item.get("duration_seconds"))
        if duration is None and (milliseconds := _number(item.get("duration_ms"))) is not None:
            duration = milliseconds / 1000
        if duration is not None:
            row["duration_seconds"] = duration
        size = _number(item.get("size_bytes", item.get("file_size", item.get("length"))))
        if size is not None and (type(size) is int or size.is_integer()):
            row["size_bytes"] = int(size)
        output.append(row)
        seen.add(asset)
        if len(output) >= MAX_SOURCE_MEDIA:
            break
    return output


class _HTMLMedia(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.items = []
        self.video = None

    def handle_starttag(self, tag, attrs):
        if len(self.items) >= MAX_MEDIA_INPUTS:
            return
        attrs = dict(attrs)
        if tag == "img":
            self.items.append({"type": "image", "url": attrs.get("src") or attrs.get("data-src"),
                               "alt_text": attrs.get("alt")})
        elif tag == "video":
            self.video = {"type": "video", "url": attrs.get("src"), "thumbnail_url": attrs.get("poster")}
            self.items.append(self.video)
        elif tag == "source" and self.video is not None and not self.video.get("url"):
            # Ignore HLS and keep looking for a directly attachable MP4 source.
            mime = str(attrs.get("type") or "").split(";", 1)[0].lower()
            if mime in VIDEO_TYPES or attrs.get("src", "").split("?", 1)[0].lower().endswith((".mp4", ".mov")):
                self.video.update(url=attrs.get("src"), content_type=mime)

    def handle_endtag(self, tag):
        if tag == "video":
            self.video = None


def _with_previews(items):
    """A streaming/page URL can still offer a source-provided static preview."""
    output = []
    for item in items[:MAX_MEDIA_INPUTS]:
        output.append(item)
        if isinstance(item, dict) and item.get("thumbnail_url"):
            output.append({"type": "image", "url": item["thumbnail_url"], "alt_text": item.get("alt_text")})
    return output


def extract_html_media(html, source_url):
    if not isinstance(html, str) or not html:
        return []
    parser = _HTMLMedia()
    try:
        parser.feed(html[:100_000])
    except (ValueError, TypeError):
        pass
    return normalize_media(_with_previews(parser.items), source_url)


def extract_rss_media(element, source_url):
    """Read Media RSS, RSS/Atom enclosures and embedded article markup only."""
    items, html = [], []
    for child in element.iter():
        if len(items) >= MAX_MEDIA_INPUTS:
            break
        tag = child.tag.rsplit("}", 1)[-1].lower()
        namespace = child.tag.rsplit("}", 1)[0].lstrip("{") if "}" in child.tag else ""
        media_tag = "search.yahoo.com/mrss" in namespace
        if (tag in {"content", "thumbnail"} and media_tag or tag == "enclosure"
                or tag == "link" and child.get("rel") == "enclosure"):
            attrs = child.attrib
            item = {"url": attrs.get("url") or attrs.get("href"),
                    "type": "image" if tag == "thumbnail" else attrs.get("medium", ""),
                    "content_type": attrs.get("type", ""),
                    "duration_seconds": attrs.get("duration"),
                    "size_bytes": attrs.get("fileSize", attrs.get("length"))}
            items.append(item)
        elif tag in {"img", "video"}:
            items.append({"type": "image" if tag == "img" else "video", "url": child.get("src"),
                          "thumbnail_url": child.get("poster"), "alt_text": child.get("alt")})
        elif tag == "content" and child.get("src"):
            items.append({"url": child.get("src"), "content_type": child.get("type", "")})
        if tag in {"description", "summary", "encoded", "content"} and not media_tag and child.text:
            html.append(child.text)
    normalized = normalize_media(_with_previews(items), source_url)
    for body in html[:8]:
        normalized.extend(extract_html_media(body, source_url))
    return normalize_media(normalized, source_url)


def extract_x_media(raw, source_url):
    """Keep original X photos and the highest-bitrate direct MP4 video variant."""
    if not isinstance(raw, dict):
        return []
    legacy = raw.get("legacy") if isinstance(raw.get("legacy"), dict) else raw
    candidates = legacy.get("media", [])
    for key in ("extended_entities", "entities"):
        group = legacy.get(key)
        if isinstance(group, dict) and isinstance(group.get("media"), list):
            candidates = group["media"]
            break
    if not isinstance(candidates, list):
        return []
    items = []
    for entry in candidates[:MAX_MEDIA_INPUTS]:
        if not isinstance(entry, dict):
            continue
        kind = entry.get("type")
        if isinstance(kind, str) and kind in {"video", "animated_gif"}:
            info = entry.get("video_info") if isinstance(entry.get("video_info"), dict) else entry
            variants = info.get("variants", [])
            choices = []
            if isinstance(variants, list):
                for variant in variants[:16]:
                    if not isinstance(variant, dict):
                        continue
                    asset = _url(variant.get("url"), source_url)
                    mime = variant.get("content_type", variant.get("contentType"))
                    if asset and (_format(asset) in VIDEO_EXTENSIONS or not _format(asset)
                                  and isinstance(mime, str) and mime in VIDEO_TYPES):
                        choices.append((_number(variant.get("bitrate", variant.get("bit_rate"))) or 0, asset))
            preview = entry.get("thumbnail_url") or entry.get("preview_image_url") or entry.get("media_url_https")
            direct = _url(entry.get("url"), source_url)
            mime = entry.get("content_type", entry.get("mime_type"))
            if direct and not (_format(direct) in VIDEO_EXTENSIONS or not _format(direct)
                               and isinstance(mime, str) and mime in VIDEO_TYPES):
                direct = None
            if choices:
                direct = max(choices, key=lambda pair: (pair[0], pair[1]))[1]
            item = {"type": "video", "url": direct, "thumbnail_url": preview,
                    "alt_text": entry.get("alt_text", entry.get("ext_alt_text")),
                    "duration_ms": info.get("duration_millis", info.get("duration_ms")),
                    "duration_seconds": entry.get("duration_seconds"), "size_bytes": entry.get("size_bytes")}
            if kind == "animated_gif" or entry.get("animated") is True:
                item["animated"] = True
            dimensions = entry.get("original_info", entry)
            if isinstance(dimensions, dict):
                item.update({key: dimensions[key] for key in ("width", "height") if key in dimensions})
            items.append(item)
            if preview:
                items.append({"type": "image", "url": preview, "alt_text": item.get("alt_text")})
        else:
            # The short t.co `url` on a photo entity is a page link, not the file.
            items.append({**entry, "url": entry.get("media_url_https") or entry.get("media_url") or entry.get("url")})
    return normalize_media(items, source_url)


def extract_source_media(item, source_url):
    """JSON/RSS adapter input; only supplied file fields or article HTML count."""
    if not isinstance(item, dict):
        return []
    items = []
    for key in ("media", "media_content", "enclosures", "images"):
        values = item.get(key)
        if isinstance(values, list):
            for value in values[:MAX_MEDIA_INPUTS]:
                items.append({"type": "image", "url": value} if isinstance(value, str) else value)
    for key in ("image_url", "image", "thumbnail"):
        value = item.get(key)
        if isinstance(value, str):
            items.append({"type": "image", "url": value})
        elif isinstance(value, dict):
            items.append({"type": "image", **value})
    result = normalize_media(items, source_url)
    result.extend(extract_html_media(item.get("summary", ""), source_url))
    return normalize_media(result, source_url)


def _fits(item):
    size = item.get("size_bytes")
    limit = {"image": MAX_IMAGE_BYTES, "gif": MAX_GIF_BYTES, "video": MAX_VIDEO_BYTES}[item["type"]]
    return (size is None or size <= limit) and (item["type"] != "video"
            or "duration_seconds" not in item or 0.5 <= item["duration_seconds"] <= MAX_VIDEO_SECONDS)


def select_post_media(news, cfg=None, *, now=None, explicit_only=False):
    """Choose authorized attachments from one cited source, retaining attribution.

    Missing, malformed or unmatched permissions omit optional files only. Buffer
    invokes this again before a new create, so a saved attachment/rights marker
    cannot bypass a removed permission. Already submitted posts are not changed.
    """
    editorial = (cfg or {}).get("editorial", {})
    if (editorial.get("include_source_media", True) is not True
            or editorial.get("include_source_url", True) is not True or not isinstance(news, list)):
        return []
    try:
        checked_at = now or now_utc()
        permissions = {(item["source_url"], item["media_url"]): item
                       for item in validate_source_media_permissions(
                           editorial.get("source_media_permissions", []))
                       if (not item.get("expires_at") or parse_date(item["expires_at"]) > checked_at)
                       and (not explicit_only or item.get("presentation") == "attachment")}
    except ValueError:
        return []
    if not permissions:
        return []
    minimum = _number(editorial.get("min_trust", 0)) or 0
    ordered = sorted((item for item in news[:100] if isinstance(item, dict)),
                     key=lambda item: not bool(item.get("primary_source")))
    for source in ordered:
        if not _url(source.get("url")) or (_number(source.get("trust", 0)) or 0) < minimum:
            continue
        supplied = source.get("media")
        if not supplied and isinstance(source.get("x_context"), dict):
            supplied = source["x_context"].get("media")
        media = normalize_media(supplied, source.get("url"))
        if explicit_only:
            # These exact source/file bindings come from local operator records,
            # never an RSS field, model response or source's assertion of rights.
            registered = [{**p["asset"], "url": p["media_url"]}
                          for p in permissions.values()
                          if p["source_url"] == source["url"] and p.get("asset")]
            media = normalize_media(registered + media, source["url"])
        for item in media:
            alt = item.get("alt_text")
            if alt and (blocked(alt, {"editorial": editorial}) or unsupported_trend_claim(alt)):
                # Alt text is public too. Remove an excluded caption without
                # losing the source attachment or holding up the written post.
                item.pop("alt_text")
        authorized = _authorized_media(media, permissions)
        video = next((item for item in authorized if item["type"] == "video" and _fits(item)), None)
        if video:
            return [video]
        gif = next((item for item in authorized if item["type"] == "gif" and _fits(item)), None)
        if gif:
            return [gif]
        images = [item for item in authorized if item["type"] == "image" and _fits(item)]
        # Saved normalized video metadata can supply a preview without a second
        # entry, including when the known duration/size exceeds the API limit.
        if not images:
            previews = normalize_media([{"type": "image", "url": item.get("thumbnail_url")}
                                        for item in media if item.get("thumbnail_url")], source.get("url"))
            images = _authorized_media(previews, permissions)
        if images:
            return images[:4]
    return []


def media_fingerprint(item):
    """Bind reviewed metadata and an operator declaration, not a legal finding."""
    return hashlib.sha256(json.dumps(item, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def validate_attachment_intent(evidence, text):
    """Load only a fixed, source-attributed attachment set approved with the text.

    This validates stored intent. The live registry, expiration, pause, source
    evidence and publication result must still be checked by their existing gates.
    """
    intent = evidence.get("attachment_intent")
    media = evidence.get("media")
    if (not isinstance(intent, dict) or set(intent) != {"version", "asset_fingerprints"}
            or type(intent["version"]) is not int or intent["version"] != 1
            or not isinstance(media, list) or not 1 <= len(media) <= 4
            or not isinstance(intent["asset_fingerprints"], list)
            or len(intent["asset_fingerprints"]) != len(media)):
        raise ValueError("Invalid approved attachment intent")
    claims, news = evidence.get("claims"), evidence.get("news")
    if not isinstance(claims, list) or not isinstance(news, list):
        raise ValueError("Missing approved attachment evidence")
    cited = {claim["source_id"] for claim in claims
             if isinstance(claim, dict) and isinstance(claim.get("source_id"), str)}
    urls = {row["url"] for row in news
            if isinstance(row, dict) and row.get("id") in cited
            and isinstance(row.get("url"), str) and row["url"] in text.splitlines()}
    fingerprints, source_urls, kinds = [], set(), []
    for item in media:
        if not isinstance(item, dict):
            raise ValueError("Invalid approved attachment metadata")
        rights = item.get("rights")
        if not isinstance(rights, dict) or rights.get("verified_by") != "operator_config":
            raise ValueError("Missing operator attachment declaration")
        permission = {k: v for k, v in rights.items() if k != "verified_by"}
        [validated] = validate_source_media_permissions([permission])
        normalized = normalize_media([item])
        if (validated.get("presentation") != "attachment" or not normalized
                or item.get("source_url") not in urls
                or item.get("source_url") != validated["source_url"]
                or item.get("url") != validated["media_url"]
                or normalized[0] != {k: v for k, v in item.items() if k != "rights"}
                or not _fits(normalized[0])):
            raise ValueError("Attachment differs from approved source or declaration")
        fingerprints.append(media_fingerprint(item))
        source_urls.add(item["source_url"])
        kinds.append(item["type"])
    if (fingerprints != intent["asset_fingerprints"] or len(set(fingerprints)) != len(fingerprints)
            or len(source_urls) != 1 or len(kinds) > 1 and set(kinds) != {"image"}):
        raise ValueError("Attachment set differs from approved intent")
    return copy.deepcopy(media)


def prepare_media_evidence(news, cfg, now):
    """Prepare optional media BEFORE independent text audit, with no I/O.

    Callers supply only actually cited sources and keep the result unchanged
    through audit and persistence. File ownership is operator-declared; a local
    checksum does not verify hosted bytes and no visual facts are inferred.
    """
    copied = copy.deepcopy(news)
    explicit = select_post_media(copied, cfg, now=now, explicit_only=True)
    media = explicit or select_post_media(copied, cfg, now=now)
    editorial = cfg.get("editorial", {})
    permissions = validate_source_media_permissions(editorial.get("source_media_permissions", []))
    sources = {row["url"] for row in copied if isinstance(row, dict) and isinstance(row.get("url"), str)}
    relevant = [p for p in permissions if p["source_url"] in sources]
    # The independent auditor receives the same metadata that will be persisted;
    # do not pretend it has downloaded/seen the pixels.
    for row in copied:
        if isinstance(row, dict):
            attached = [item for item in explicit if item["source_url"] == row.get("url")]
            if attached:
                row["media"] = normalize_media(attached + normalize_media(row.get("media", []), row["url"]), row["url"])
    from .publication import x_status_id
    native_quote = any(x_status_id(url) for url in sources)
    has_source_media = any(row.get("media") or isinstance(row.get("x_context"), dict)
                           and row["x_context"].get("media") for row in copied if isinstance(row, dict))
    requested = [p for p in relevant if p.get("presentation") == "attachment"]
    fallback_form = "native_quote" if native_quote else "attachment" if media else "text"
    if explicit:
        form, reason = "attachment", "authorized_attachment"
    elif requested and all(p.get("expires_at") and parse_date(p["expires_at"]) <= now for p in requested):
        form, reason = fallback_form, "permission_expired"
    elif editorial.get("include_source_media", True) is not True:
        form, reason = fallback_form, "media_disabled"
    elif requested:
        form, reason = fallback_form, (
            "media_constraints" if has_source_media or any(p.get("asset") for p in requested) else "missing_hosted_asset")
    elif native_quote:
        form, reason = "native_quote", "native_quote_preferred"
    else:
        form = "attachment" if media else "text"
        if editorial.get("include_source_media", True) is not True:
            reason = "media_disabled"
        elif media:
            reason = "authorized_attachment"
        elif relevant and all(p.get("expires_at") and parse_date(p["expires_at"]) <= now for p in relevant):
            reason = "permission_expired"
        elif relevant:
            reason = "media_constraints" if has_source_media else "missing_hosted_asset"
        else:
            reason = "missing_authorization" if has_source_media else "no_media"
    bases = {item["rights"]["basis"] for item in media}
    selection = {"version": 1, "format": form, "reason": reason,
                 "rights_status": next(iter(bases)) if len(bases) == 1 else "mixed" if bases else "unknown",
                 "media_count": len(media) if form == "attachment" else 0}
    result = {"news": copied, "media": media, "media_selection": selection}
    if explicit:
        result["attachment_intent"] = {"version": 1, "asset_fingerprints": [media_fingerprint(m) for m in media]}
    return result


def sanitize_record_media(record):
    """Retain legacy record shapes and discard only malformed optional media."""
    if not isinstance(record, dict) or "media" not in record:
        return record
    result = dict(record)
    media = normalize_media(result.pop("media"), result.get("url"))
    if media:
        result["media"] = media
    return result


def sanitize_report_media(report):
    if not isinstance(report, dict):
        return report
    result = dict(report)
    if isinstance(result.get("records"), list):
        result["records"] = [sanitize_record_media(row) for row in result["records"]]
    if isinstance(result.get("baseline"), dict):
        result["baseline"] = dict(result["baseline"])
        records = result["baseline"].get("records")
        if isinstance(records, list):
            result["baseline"]["records"] = [sanitize_record_media(row) for row in records]
    return result
