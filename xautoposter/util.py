import hashlib
import html
import re
import unicodedata
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


def now_utc():
    return datetime.now(UTC)


def iso(dt):
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def parse_date(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        try:
            dt = parsedate_to_datetime(str(value))
        except (ValueError, TypeError, OverflowError):
            return None
    # Undated / ambiguous naive dates never pass freshness gates.
    return dt.astimezone(UTC) if dt and dt.tzinfo else None


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalize(text):
    return re.sub(r"\W+", "", unicodedata.normalize("NFKC", text).casefold())


def canonical_url(value):
    p = urlsplit(value.strip())
    if p.scheme not in ("https", "http") or not p.hostname or p.username or p.password:
        raise ValueError("Invalid public source URL")
    query = [
        (k, v)
        for k, v in parse_qsl(p.query, keep_blank_values=True)
        if not k.lower().startswith("utm_") and k.lower() not in ("fbclid", "gclid", "ref")
    ]
    return urlunsplit(
        (
            p.scheme.lower(),
            p.netloc.lower(),
            p.path or "/",
            urlencode(sorted(query)),
            "",
        )
    )


class _Text(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self.skip:
            self.skip -= 1

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def clean_text(value):
    parser = _Text()
    parser.feed(value or "")
    return re.sub(r"\s+", " ", html.unescape(" ".join(parser.parts))).strip()


def similarity(a, b):
    # CJK-friendly character trigrams plus word overlap; semantic checks also run in AI audit.
    a, b = normalize(a), normalize(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0

    def grams(s):
        return {s[i : i + 3] for i in range(max(1, len(s) - 2))}

    ga, gb = grams(a), grams(b)
    return len(ga & gb) / max(1, min(len(ga), len(gb)))


def weighted_length(text):
    # Conservative X count: URL=23, codepoints outside X's weight-1 ranges=2.
    # Multi-codepoint emoji are overcounted, never undercounted.
    text = unicodedata.normalize("NFC", text)
    links = re.findall(r"https?://[^\s]+", text)
    rest = re.sub(r"https?://[^\s]+", "", text)

    def weight(ch):
        n = ord(ch)
        return (
            1
            if (
                n <= 0x10FF
                or 0x2000 <= n <= 0x200D
                or 0x2010 <= n <= 0x201F
                or 0x2032 <= n <= 0x2037
            )
            else 2
        )

    return sum(map(weight, rest)) + 23 * len(links)


def safe_error(exc):
    # HTTP/database exceptions may embed credentials, URL queries or untrusted body text.
    from .security import redact

    return redact(
        type(exc).__name__
        + ": "
        + getattr(exc, "safe_message", "operation failed; inspect provider dashboard")
    )
