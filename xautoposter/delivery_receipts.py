"""Verified own-post identities from ordinary Buffer reconciliation, without reads.

The quoted source is never our own X identity. These receipts preserve a checked
provider result; they confer no publication or analytics permission.
"""

import json
import re
from urllib.parse import urlsplit

from .publication import matches_publication, publication_for, x_status_id
from .util import digest, iso, parse_date


KEYS = {"version", "provider", "account_id", "channel_id", "buffer_id", "x_id",
        "external_url", "published_at", "observed_at", "text_hash", "quote_id"}


def external_identity(url):
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url)
        if parts.query or parts.fragment:
            return None
        return x_status_id(url)
    except ValueError:
        return None


def source_identities(post):
    evidence = json.loads(post["evidence_json"])
    ids = {x_status_id(row.get("url")) for row in evidence.get("news", []) if isinstance(row, dict)}
    ids.add(publication_for(post, legacy_if_unpinned=True)["quote_id"])
    return ids - {None}


def make_receipt(post, remote, *, channel_id, account_id, now):
    """Fail closed for analytics only; absence never blocks publishing reconciliation."""
    if (not isinstance(account_id, str) or not re.fullmatch(r"[1-9][0-9]{0,24}", account_id)
            or not isinstance(channel_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", channel_id)):
        return None
    try:
        wire = publication_for(post, legacy_if_unpinned=True)
        xid = external_identity(remote.get("externalLink"))
        published = parse_date(remote.get("sentAt"))
        if (not xid or xid in source_identities(post) or not published or published > now
                or remote.get("status") != "sent" or remote.get("channelId") != channel_id
                or not isinstance(remote.get("id"), str)
                or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", remote["id"])
                or post.get("buffer_id") not in (None, remote["id"])
                or not matches_publication(remote, wire)):
            return None
        actor = urlsplit(remote["externalLink"]).path.split("/")[1]
        if actor.isdecimal() and actor != account_id:
            return None
        if post.get("published_at"):
            stored_published = parse_date(post["published_at"])
            # Publishing persists util.iso() seconds, while Buffer retains
            # milliseconds. Compare that exact canonical second; never round
            # the provider's future-time check above or accept a wider window.
            if (not stored_published or stored_published > now
                    or iso(stored_published) != iso(published)):
                return None
        return {"version": 1, "provider": "buffer", "account_id": account_id,
                "channel_id": channel_id, "buffer_id": remote["id"], "x_id": xid,
                "external_url": remote["externalLink"], "published_at": iso(published),
                "observed_at": iso(now), "text_hash": digest(wire["text"]), "quote_id": wire["quote_id"]}
    except (ValueError, TypeError, KeyError, AttributeError):
        return None


def read_receipt(post, account_id, *, now=None):
    """Revalidate the saved identity against immutable publication and account."""
    try:
        receipt = json.loads(post["evidence_json"]).get("delivery_receipt")
        if not isinstance(receipt, dict) or set(receipt) != KEYS:
            return None
        if now is not None and (not parse_date(receipt.get("observed_at"))
                                or parse_date(receipt["observed_at"]) > now):
            return None
        wire = publication_for(post, legacy_if_unpinned=True)
        if (type(receipt["version"]) is not int or receipt["version"] != 1
                or receipt["provider"] != "buffer" or receipt["account_id"] != account_id
                or receipt["buffer_id"] != post["buffer_id"]
                or receipt["x_id"] != external_identity(receipt["external_url"])
                or receipt["x_id"] in source_identities(post)
                or receipt["quote_id"] != wire["quote_id"] or receipt["text_hash"] != digest(wire["text"])
                or iso(parse_date(receipt["published_at"])) != iso(parse_date(post["published_at"]))):
            return None
        remote = {"id": receipt["buffer_id"], "channelId": receipt["channel_id"], "status": "sent",
                  "text": wire["text"], "sentAt": receipt["published_at"],
                  "externalLink": receipt["external_url"],
                  "metadata": {"__typename": "TwitterPostMetadata", "retweet":
                               {"id": wire["quote_id"]} if wire["quote_id"] else None}}
        return receipt if make_receipt(post, remote, channel_id=receipt["channel_id"],
                                       account_id=account_id, now=parse_date(receipt["observed_at"])) == receipt else None
    except (ValueError, TypeError, KeyError, AttributeError):
        return None
