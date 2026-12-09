"""RSS/Atom and configurable JSON APIs. Sources are data, never instructions."""

import logging
import os
import xml.etree.ElementTree as ET
from xml.parsers import expat
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

from .util import canonical_url, clean_text, digest, iso, normalize, parse_date
from .security import OutboundPolicyError, public_url, sensitive
from .editorial import news_blocked
from .media import extract_rss_media, extract_source_media
from .transport import RemoteError, network_error_kind
from .project_supply import ProjectSourceError, load_project_bundle

log = logging.getLogger(__name__)
RSS_XML_POLICY_VERSION = "xml-events-1"


def source_failure_reason(error):
    """Fixed diagnostic codes only; never expose source text or exceptions."""
    if isinstance(error, ProjectSourceError):
        return error.code
    if isinstance(error, XMLPolicyError):
        return error.code if error.code in {"xml_size_limit", "xml_structure_limit", "xml_declarations_blocked", "html_instead_of_rss", "unexpected_xml_document"} else "xml_policy_rejected"
    if isinstance(error, OutboundPolicyError):
        return error.code if error.code in {"dns_failed", "dns_empty", "dns_result_limit", "non_public_dns"} else "outbound_policy_rejected"
    if isinstance(error, RemoteError):
        if type(error.status) is int and 300 <= error.status < 400:
            return "redirect_not_followed"
        if error.status == 429:
            return "rate_limited"
        return error.kind if error.kind in {"dns_failed", "tls_certificate", "tls_handshake", "network_timeout", "connection_refused", "http_protocol", "response_size_limit"} else "http_or_transport_error"
    if isinstance(error, UnicodeError):
        return "unsupported_feed_encoding"
    if isinstance(error, ET.ParseError):
        return "invalid_xml"
    kind = network_error_kind(error)
    return kind if kind in {"dns_failed", "tls_certificate", "tls_handshake", "network_timeout", "connection_refused", "http_protocol"} else "source_or_item_format_error"


class XMLPolicyError(ValueError):
    """A fixed code; never retain a feed's text or an external resource address."""

    def __init__(self, code):
        super().__init__("RSS XML policy rejected")
        self.code = code


def safe_xml_root(body):
    """Reject actual declarations before building a tree; CDATA is only text."""
    if not isinstance(body, bytes) or len(body) > 2_000_000:
        raise XMLPolicyError("xml_size_limit")
    text = body.decode("utf-8-sig")
    parser = expat.ParserCreate()

    def prohibited(*args):
        raise XMLPolicyError("xml_declarations_blocked")

    depth, elements = 0, 0

    def start_element(*args):
        nonlocal depth, elements
        depth += 1
        elements += 1
        if depth > 128 or elements > 25000:
            raise XMLPolicyError("xml_structure_limit")

    def end_element(*args):
        nonlocal depth
        depth -= 1

    parser.StartDoctypeDeclHandler = prohibited
    parser.EntityDeclHandler = prohibited
    parser.ExternalEntityRefHandler = prohibited
    parser.StartElementHandler = start_element
    parser.EndElementHandler = end_element
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    # Never create an external parser, resolve identifiers, or disable deferral.
    try:
        parser.Parse(text, True)
    except expat.ExpatError:
        raise ET.ParseError("Invalid RSS XML") from None
    return ET.fromstring(text)


@dataclass
class News:
    id: str
    source_id: str
    url: str
    title: str
    summary: str
    published_at: str
    trust: float
    primary_source: int
    publisher: str
    title_hash: str
    media: list = field(default_factory=list)


def validate_url(url, allowed_domains, *, resolve=True):
    return public_url(url, allowed_domains, resolve=resolve)


def path_value(obj, path):
    for key in path.split("."):
        obj = obj[key]
    return obj


def parse_rss(body, limit=100):
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("RSS sample limit must be 1..100")
    root = safe_xml_root(body)
    root_type = root.tag.rsplit("}", 1)[-1].lower()
    if root_type not in ("rss", "feed", "rdf"):
        raise XMLPolicyError("html_instead_of_rss" if root_type == "html" else "unexpected_xml_document")
    items = []
    for elem in root.iter():
        if elem.tag.rsplit("}", 1)[-1] not in ("item", "entry"):
            continue
        values = {}
        for child in elem:
            tag = child.tag.rsplit("}", 1)[-1]
            if tag == "link" and child.get("href"):
                if child.get("rel", "alternate") == "alternate":
                    values["url"] = child.get("href")
            elif tag == "link":
                values["url"] = child.text
            elif tag == "title":
                values["title"] = "".join(child.itertext())
            elif (
                tag in ("pubDate", "published", "date")
                or tag == "updated"
                and "published_at" not in values
            ):
                values["published_at"] = child.text
            elif tag in ("description", "summary", "encoded", "content") and "search.yahoo.com/mrss" not in child.tag:
                values["summary"] = "".join(child.itertext())
        media = extract_rss_media(elem, values.get("url"))
        if media:
            values["media"] = media
        items.append(values)
        if len(items) >= limit:
            break
    return items


class Collector:
    def __init__(self, http, cfg):
        self.http, self.cfg = http, cfg
        self.handlers = {"rss": self.rss, "json": self.json_api, "x_snapshot": self.x_snapshot}
        self.snapshot_items = {}
        self.errors = []
        self.diagnostics = []

    def register(self, kind, handler):
        self.handlers[kind] = handler

    def set_snapshot(self, source_id, items):
        """Inject already validated durable candidates; never perform X reads here."""
        self.snapshot_items[source_id] = [dict(item) for item in items]

    def x_snapshot(self, src):
        return self.snapshot_items.get(src["id"], [])

    def rss(self, src):
        body, _ = self.http.request(src["url"], safe_read=True, attempts=2)
        return parse_rss(body, self.cfg["collection"]["max_items_per_source"])

    def json_api(self, src):
        if "single_item" in src and type(src["single_item"]) is not bool:
            raise ValueError("Source single_item flag must be boolean")
        headers = {}
        if src.get("token_env"):
            token = os.environ[src["token_env"]]
            headers["Authorization"] = "Bearer " + token
        data, _ = self.http.json(src["url"], headers=headers, safe_read=True, attempts=2)
        items = path_value(data, src["items_path"]) if src.get("items_path") else data
        if src.get("single_item") is True:
            if not isinstance(items, dict):
                raise ValueError("API single item must be an object")
            items = [items]
        elif not isinstance(items, list):
            raise ValueError("API items must be an array")
        output = []
        for item in items[: self.cfg["collection"]["max_items_per_source"]]:
            try:
                mapped = {k: path_value(item, v) for k, v in src["fields"].items()}
                media = extract_source_media(item, mapped.get("url"))
                if media:
                    mapped["media"] = media
                # Only an operator-declared UTC field may supply its missing
                # offset (e.g. WordPress date_gmt). Never guess a feed timezone.
                if src.get("published_timezone") == "UTC":
                    value = datetime.fromisoformat(str(mapped["published_at"]).replace("Z", "+00:00"))
                    if value.tzinfo is None:
                        mapped["published_at"] = iso(value.replace(tzinfo=UTC))
                output.append(mapped)
            except (KeyError, TypeError, IndexError, ValueError):
                log.warning("source_item_skipped source=%s", src["id"])
        return output

    def collect(self, now):
        output = []
        self.errors = []
        self.diagnostics = []
        c = self.cfg["collection"]
        sources = [s for s in self.cfg["sources"] if s.get("enabled")]

        def fetch(src):
            local = []
            row = {"source": src["id"], "status": "read_ok", "sampled_items": 0,
                   "eligible_recent_items": 0, "filter_counts": {}}
            counts, dates = Counter(), []
            try:
                if src["kind"] not in ("x_snapshot", "local_project"):
                    validate_url(src["url"], src["allowed_domains"])
                if src["kind"] == "local_project":
                    raw, project_diagnostic = load_project_bundle(src, now, c)
                    row["project_supply"] = project_diagnostic
                else:
                    raw = self.handlers[src["kind"]](src)
                if not isinstance(raw, list):
                    raise ValueError("API items must be an array")
                for item in raw[: c["max_items_per_source"]]:
                    row["sampled_items"] += 1
                    try:
                        if isinstance(item, dict) and (published := parse_date(item.get("published_at"))):
                            dates.append(published)
                        news, reason = self.convert_with_reason(src, item, now)
                        counts[reason] += 1
                        if news:
                            converted = asdict(news)
                            if src["kind"] == "local_project":
                                converted["project_context"] = item["project_context"]
                            local.append(converted)
                    except (ValueError, KeyError, TypeError, OverflowError):
                        counts["article_url_or_item_invalid"] += 1
                        log.warning("source_item_skipped source=%s", src["id"])
            except Exception as ex:
                log.warning("source_unavailable source=%s type=%s", src["id"], type(ex).__name__)
                row.update(status="unavailable", reason=source_failure_reason(ex))
                return [], {"source": src["id"], "error_type": type(ex).__name__}, row
            row.update(eligible_recent_items=len(local), filter_counts=dict(sorted(counts.items())))
            if dates:
                row["newest_claimed_published_at_utc"] = iso(max(dates))
            return local, None, row

        # Each source is independent; preserve configuration order in the final merge.
        with ThreadPoolExecutor(max_workers=c.get("max_parallel_sources", 3)) as pool:
            for items, error, diagnostic in pool.map(fetch, sources):
                output.extend(items)
                self.diagnostics.append(diagnostic)
                if error:
                    self.errors.append(error)
        return output

    def convert(self, src, item, now):
        return self.convert_with_reason(src, item, now)[0]

    def convert_with_reason(self, src, item, now):
        """Classify the same filters used for production; no weaker fallback."""
        if not isinstance(item, dict):
            raise ValueError("Source item must be an object")
        c = self.cfg["collection"]
        source_chars = src.get("max_source_chars", c["max_source_chars"])
        published = parse_date(item.get("published_at"))
        if not published:
            return None, "missing_or_ambiguous_date"
        if published < now - timedelta(hours=c["max_age_hours"]):
            return None, "older_than_window"
        if published > now + timedelta(minutes=c["future_tolerance_minutes"]):
            return None, "future_date"
        url = canonical_url(item["url"])
        # Validate links without fetching article pages or automatically following redirects.
        validate_url(url, src["allowed_domains"], resolve=False)
        title = clean_text(item.get("title", ""))
        summary = clean_text(item.get("summary", ""))
        # Check the whole supplied text before truncation; never pay to rank excluded news.
        if news_blocked({"title": title, "summary": summary}, self.cfg):
            return None, "political_or_operator_excluded"
        title = title[:300]
        if not title:
            return None, "missing_title"
        if len(summary[:source_chars]) < 40:
            return None, "insufficient_summary"
        if "prerelease" in item:
            if type(item["prerelease"]) is not bool:
                return None, "invalid_release_metadata"
            prefix = "官方发布元数据：预发布构建。" if item["prerelease"] else "官方发布元数据：非预发布构建。"
            summary = prefix + summary
        if src.get("kind") not in ("x_snapshot", "local_project"):
            summary = summary[:source_chars]
        if sensitive(title + " " + summary):
            return None, "credential_like_text"
        return News(
            digest(url),
            src["id"],
            url,
            title,
            summary,
            iso(published),
            src["trust"],
            int(src.get("primary", False)),
            src.get("publisher", urlsplit(url).hostname),
            digest(normalize(title)),
            extract_source_media(item, url),
        ), "eligible"
