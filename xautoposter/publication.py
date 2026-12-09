"""Deterministic Buffer presentation without rewriting approved source evidence.

The approved post keeps its complete text and citation URLs. A publication marker
records the exact comment and native quote identity before any remote mutation,
so retries and reconciliation do not choose a different representation later.
"""

import copy
import json
import re
from urllib.parse import urlsplit

from .media import validate_attachment_intent


_STATUS_ID = re.compile(r"[1-9][0-9]{0,24}\Z")
_STATUS_PATH = re.compile(r"/(?:[A-Za-z0-9_]{1,15}|[1-9][0-9]{15,24}|i/web)/status/([1-9][0-9]{0,24})/?\Z")
_X_HOSTS = {"x.com", "www.x.com", "twitter.com", "www.twitter.com"}
_PUBLICATION_KEYS = {"version", "text", "quote_id", "quote_url"}


def x_status_id(url):
    """Return the identity of an ordinary HTTPS X status URL, or None.

    A copied link may have tracking parameters or a fragment; neither changes
    its status identity. Credentials, nonstandard ports, lookalike hosts,
    percent-encoded paths and non-status pages never qualify.
    """
    if (not isinstance(url, str) or not url or len(url) > 4096
            or any(character.isspace() or ord(character) < 32 or ord(character) == 127
                   for character in url)):
        return None
    try:
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or parsed.hostname not in _X_HOSTS
                or parsed.username is not None or parsed.password is not None
                or parsed.port not in (None, 443)):
            return None
        match = _STATUS_PATH.fullmatch(parsed.path)
        return match.group(1) if match else None
    except (ValueError, TypeError, UnicodeError):
        return None


def _remote_quote(remote):
    """Return (valid, identity), distinguishing malformed metadata from absence."""
    if not isinstance(remote, dict):
        return False, None
    metadata = remote.get("metadata")
    if metadata is None:
        return True, None
    if not isinstance(metadata, dict):
        return False, None
    if ("twitter" in metadata
            or metadata.get("__typename") not in (None, "TwitterPostMetadata")):
        return False, None
    retweet = metadata.get("retweet")
    if retweet is None:
        return True, None
    if not isinstance(retweet, dict):
        return False, None
    identity = retweet.get("id")
    if not isinstance(identity, str) or not _STATUS_ID.fullmatch(identity):
        return False, None
    return True, identity


def remote_quote_id(remote):
    """Read Buffer's output metadata union, never its nested input shape."""
    valid, identity = _remote_quote(remote)
    return identity if valid else None


def matches_publication(remote, expected):
    """Require exact comment and quote identity, including an expected no-quote.

    A ledger needs only ``text`` and ``quote_id`` here; full publication markers
    are validated separately when loaded from the approved post evidence.
    """
    if (not isinstance(remote, dict) or not isinstance(expected, dict)
            or not isinstance(expected.get("text"), str)
            or "quote_id" not in expected
            or remote.get("text") != expected["text"]):
        return False
    identity = expected["quote_id"]
    if identity is not None and (not isinstance(identity, str) or not _STATUS_ID.fullmatch(identity)):
        return False
    valid, observed = _remote_quote(remote)
    return valid and observed == identity


def _post_text(post):
    if not isinstance(post, dict) or not isinstance(post.get("text"), str):
        raise ValueError("Invalid approved post text")
    return post["text"]


def _evidence(post):
    raw = post.get("evidence_json", "{}")
    try:
        evidence = json.loads(raw) if isinstance(raw, str) else copy.deepcopy(raw)
    except (ValueError, TypeError, RecursionError):
        return None
    return evidence if isinstance(evidence, dict) else None


def _line_text(line):
    if line.endswith("\r\n"):
        return line[:-2]
    if line.endswith(("\n", "\r")):
        return line[:-1]
    return line


def _cited_status_urls(text, evidence):
    """Return only unambiguous, actually cited status URLs in complete lines."""
    claims, news = evidence.get("claims", []), evidence.get("news", [])
    if not isinstance(claims, list) or not isinstance(news, list):
        return {}
    cited = set()
    for claim in claims:
        if (not isinstance(claim, dict) or not isinstance(claim.get("source_id"), str)
                or not claim["source_id"]):
            return {}
        cited.add(claim["source_id"])
    if not cited:
        return {}
    index = {}
    for item in news:
        if (not isinstance(item, dict) or not isinstance(item.get("id"), str)
                or not item["id"] or not isinstance(item.get("url"), str)
                or item["id"] in index):
            return {}
        index[item["id"]] = item
    if not cited <= index.keys():
        return {}
    lines = {_line_text(line) for line in text.splitlines(keepends=True)}
    urls = {}
    for source_id in cited:
        url = index[source_id]["url"]
        if url in lines and (identity := x_status_id(url)) is not None:
            urls[url] = identity
    return urls


def _comment_text(text, cited_urls, identity):
    retained = [line for line in text.splitlines(keepends=True)
                if cited_urls.get(_line_text(line)) != identity]
    return "".join(retained).rstrip("\r\n")


def _plain_publication(text):
    return {"version": 1, "text": text, "quote_id": None, "quote_url": None}


def _validate_marker(marker, text, evidence):
    if (not isinstance(marker, dict) or set(marker) != _PUBLICATION_KEYS
            or type(marker.get("version")) is not int or marker["version"] != 1
            or not isinstance(marker.get("text"), str)):
        raise ValueError("Invalid stored publication marker")
    identity, url = marker["quote_id"], marker["quote_url"]
    if "attachment_intent" in evidence:
        validate_attachment_intent(evidence, text)
        if identity is not None:
            raise ValueError("Stored quote conflicts with approved attachment intent")
    if identity is None:
        if url is not None or marker["text"] != text:
            raise ValueError("Stored publication differs from approved text")
    else:
        if (not isinstance(identity, str) or not _STATUS_ID.fullmatch(identity)
                or x_status_id(url) != identity):
            raise ValueError("Invalid stored publication quote identity")
        cited_urls = _cited_status_urls(text, evidence)
        comment = _comment_text(text, cited_urls, identity)
        if (cited_urls.get(url) != identity or not comment.strip()
                or marker["text"] != comment):
            raise ValueError("Stored publication differs from approved evidence")
    # Never reselect a source for an existing marker: its valid, persisted choice
    # remains authoritative even when a later implementation orders candidates
    # differently. Return a copy so callers cannot mutate the saved intent.
    return dict(marker)


def publication_for(post, *, legacy_if_unpinned=False):
    """Project one cited X URL into a native quote, or load its pinned intent.

    Legacy records without a marker retain their exact original representation
    during reconciliation. Invalid source evidence cannot authorize a quote;
    an invalid persisted marker is an error rather than permission to fall back.
    """
    text = _post_text(post)
    evidence = _evidence(post)
    if evidence is not None and "publication" in evidence:
        return _validate_marker(evidence["publication"], text, evidence)
    if legacy_if_unpinned or evidence is None:
        return _plain_publication(text)
    if "attachment_intent" in evidence:
        # Only newly reviewed explicit operator attachment choices override the
        # native quote default. Persisted/legacy quotes are never reinterpreted.
        validate_attachment_intent(evidence, text)
        return _plain_publication(text)
    if isinstance(evidence.get('central_review'), dict) and evidence['central_review'].get('media'):
        return _plain_publication(text)
    cited_urls = _cited_status_urls(text, evidence)
    for line in text.splitlines(keepends=True):
        url = _line_text(line)
        identity = cited_urls.get(url)
        if identity is not None:
            comment = _comment_text(text, cited_urls, identity)
            if comment.strip():
                return {"version": 1, "text": comment, "quote_id": identity, "quote_url": url}
            break
    return _plain_publication(text)


def pin_publication(post):
    """Copy a post and append its exact wire intent, retaining approved evidence."""
    publication = publication_for(post)
    evidence = _evidence(post)
    if evidence is None:
        raise ValueError("Cannot pin publication into invalid evidence")
    if "publication" in evidence:
        return dict(post)
    evidence["publication"] = publication
    return {**post, "evidence_json": json.dumps(evidence, ensure_ascii=False)}
