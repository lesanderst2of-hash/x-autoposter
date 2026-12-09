"""Fixed, isolated reader worker. No general CLI, login, shell or browser API.

Only twitter-cli's audited pure graphql/constants/parser modules are imported.
HTTP 401/403/429 or changed query IDs stop the read; no evasion or auto-upgrade.
"""

import hashlib
import importlib.metadata
import ipaddress
import json
import math
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

VERSION = "0.8.6"
SOURCE = "Agent Reach / twitter-cli restricted HTTPS reader"
MAX_BYTES = 2_000_000
HANDLE = re.compile(r"[A-Za-z0-9_]{1,15}")
ID = re.compile(r"[1-9][0-9]{0,24}")
OPERATIONS = {"SearchTimeline": "POST", "UserByScreenName": "GET",
              "UserTweets": "GET", "TweetResultByRestId": "GET"}
PURE_MODULE_HASHES = {
    "__init__.py": "c28091276a68e8845de5328c8f5077bf4e3d383f000a380caec4197416784dd9",
    "constants.py": "88c944e8f17a35f77630ebee96b7c4d962a06545559b9f831290d03208d53640",
    "exceptions.py": "67f840274b3830419bd71816e1d53767dc81ba359102c20e047bd096126503bd",
    "graphql.py": "ed9d24641c49da7c1eb5dc354a57593e949bac4ce036cb9a8c486040442bace4",
    "models.py": "1bd68903d39822911aa771f5fb26d65f45b88c819f63dc1260c778ca11de9812",
    "parser.py": "255a3399b51a70c2940bd98636fb3e3273b13a9cd0e71a49e2b6b748b7b594e7",
}


class ReaderError(Exception):
    def __init__(self, status, reason):
        self.status, self.reason = status, reason
        super().__init__(reason)


def _result(status="ok", reason=""):
    return {"status": status, "reason": reason, "actual_source": SOURCE,
            "records": [], "discoveries": [], "filter_counts": {},
            "requests_attempted": 0, "requests_completed": 0}


def _limits():
    """Apply Unix process limits before importing the optional reader package."""
    if os.name == "nt":
        return  # Parent still bounds lifetime and both output pipes on Windows.
    import resource
    for key, value in ((resource.RLIMIT_CPU, 25), (resource.RLIMIT_NOFILE, 64),
                       (resource.RLIMIT_FSIZE, 1_000_000), (resource.RLIMIT_CORE, 0)):
        resource.setrlimit(key, (value, value))
    if sys.platform != "darwin":
        resource.setrlimit(resource.RLIMIT_AS, (512_000_000, 512_000_000))


def _validate(request):
    if (not isinstance(request, dict) or set(request) != {
            "backend", "operation", "target", "max_results", "timeout_seconds", "max_requests"}
            or request["backend"] not in {"twitter-cli", "exa"}
            or request["operation"] not in {"search", "user_posts", "lookup"}
            or type(request["max_results"]) is not int or not 1 <= request["max_results"] <= 20
            or type(request["max_requests"]) is not int or not 1 <= request["max_requests"] <= 3
            or type(request["timeout_seconds"]) not in (int, float)
            or not math.isfinite(request["timeout_seconds"])
            or not 5 <= request["timeout_seconds"] <= 90):
        raise ReaderError("policy_blocked", "unsafe_operation")
    operation, target = request["operation"], request["target"]
    if operation == "search":
        valid = (isinstance(target, str) and 1 <= len(target) <= 512 and target.strip()
                 and all(ord(c) >= 32 and ord(c) != 127 for c in target))
    elif operation == "user_posts":
        valid = isinstance(target, str) and HANDLE.fullmatch(target)
    else:
        valid = (isinstance(target, list) and 1 <= len(target) <= 3
                 and all(isinstance(i, str) and ID.fullmatch(i) for i in target)
                 and len(set(target)) == len(target))
    if not valid or request["backend"] == "exa" and operation != "search":
        raise ReaderError("policy_blocked", "unsafe_operation")
    needed = 2 if operation == "user_posts" else len(target) if operation == "lookup" else 1
    if request["backend"] == "twitter-cli" and needed > request["max_requests"]:
        raise ReaderError("policy_blocked", "resource_limit")
    return request


def _path(data, *keys):
    for key in keys:
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


def _date(value):
    if not isinstance(value, str) or len(value) > 100:
        return None
    try:
        date = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
        except (ValueError, TypeError, OverflowError):
            return None
    if date.tzinfo is None or date.utcoffset() is None:
        return None
    return date.astimezone(UTC).isoformat(timespec="seconds")


def _metric(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,16}", value):
        value = int(value)
    return value if type(value) is int and 0 <= value <= 10**15 else None


def _source_media(legacy):
    """Copy only bounded attachment fields; the parent validates public URLs."""
    entities = legacy.get("extended_entities")
    if not isinstance(entities, dict) or not isinstance(entities.get("media"), list):
        entities = legacy.get("entities")
    if not isinstance(entities, dict) or not isinstance(entities.get("media"), list):
        return []
    result = []
    for entry in entities["media"][:12]:
        if not isinstance(entry, dict) or entry.get("type") not in ("photo", "video", "animated_gif"):
            continue
        item = {key: value for key in ("type", "media_url_https", "ext_alt_text")
                if isinstance(value := entry.get(key), str) and len(value) <= 4096}
        dimensions = entry.get("original_info")
        if isinstance(dimensions, dict):
            item["original_info"] = {key: value for key in ("width", "height")
                if type(value := dimensions.get(key)) is int and 1 <= value <= 32768}
        info = entry.get("video_info")
        if isinstance(info, dict):
            variants = info.get("variants", [])
            selected = []
            if isinstance(variants, list):
                for variant in variants[:16]:
                    if not isinstance(variant, dict):
                        continue
                    selected.append({key: value for key in ("url", "content_type", "bitrate")
                        if (isinstance(value := variant.get(key), str) and len(value) <= 4096)
                        or type(value) is int and 0 <= value <= 10**12})
            item["video_info"] = {"variants": selected}
            duration = _metric(info.get("duration_millis"))
            if duration is not None:
                item["video_info"]["duration_millis"] = duration
        result.append(item)
    return result


def _record(raw, observed, parse_tweet_result):
    if not isinstance(raw, dict):
        return None, "invalid_post"
    if raw.get("__typename") == "TweetWithVisibilityResults":
        # Do not interpret restricted visibility as authorization to access it.
        return None, "restricted_visibility"
    legacy = raw.get("legacy")
    if not isinstance(legacy, dict):
        return None, "invalid_post"
    if legacy.get("retweeted_status_result"):
        return None, "referenced_post"
    user = _path(raw, "core", "user_results", "result")
    if not isinstance(user, dict) or _path(user, "legacy", "protected") is True:
        return None, "protected_author"
    handle = _path(user, "core", "screen_name") or _path(user, "legacy", "screen_name")
    if not isinstance(handle, str) or not HANDLE.fullmatch(handle) or handle == "unknown":
        return None, "missing_author_identity"
    post_id = raw.get("rest_id")
    if not isinstance(post_id, str) or not ID.fullmatch(post_id):
        return None, "invalid_post"
    created = _date(legacy.get("created_at"))
    if created is None:
        return None, "invalid_date"
    tweet = parse_tweet_result(raw)
    if not tweet or not isinstance(tweet.text, str) or not 1 <= len(tweet.text) <= 25000:
        return None, "missing_original_text"
    text = tweet.text
    if any(ord(c) < 32 and c not in "\r\n\t" or ord(c) == 127 for c in text):
        return None, "invalid_post"
    # Each value comes from the real raw response, never upstream default zero.
    metrics = {k: _metric(legacy.get(v)) for k, v in {
        "likes": "favorite_count", "reposts": "retweet_count",
        "replies": "reply_count", "quotes": "quote_count"}.items()}
    metrics["views"] = _metric(_path(raw, "views", "count"))
    note = _path(raw, "note_tweet", "note_tweet_results", "result", "text")
    truncated = legacy.get("truncated") is True and not note
    reply = bool(legacy.get("in_reply_to_status_id_str"))
    quoted = bool(legacy.get("is_quote_status") or raw.get("quoted_status_result"))
    complete = not truncated and not reply and not quoted
    author_id = user.get("rest_id")
    name = _path(user, "core", "name") or _path(user, "legacy", "name")
    if not isinstance(name, str) or not 1 <= len(name) <= 200:
        name = None
    lang = legacy.get("lang")
    record = {"id": post_id, "url": "https://x.com/" + handle + "/status/" + post_id,
            "text": text, "author_id": author_id if isinstance(author_id, str)
            and ID.fullmatch(author_id) else None, "author_name": name,
            "author_handle": handle, "identity_source": "raw_x_user_expansion",
            "created_at": created, "observed_at": observed,
            "lang": lang if isinstance(lang, str) and len(lang) <= 20 else None,
            "metrics": metrics, "context_complete": complete,
            "context_reason": "truncated_original" if truncated else
            "reply_or_quote_context_missing" if reply or quoted else "",
            "evidence_scope": "public_statement_only", "source_backend": "twitter-cli",
            "is_reply": reply, "is_quote": quoted, "observations": []}
    media = _source_media(legacy)
    if media:
        record["media"] = media
    return record, "eligible"


def normalize_payload(payload, operation, observed_at, maximum, parse_tweet_result):
    """Strict schema gate: empty valid timelines differ from missing structures."""
    if not isinstance(payload, dict) or payload.get("errors"):
        raise ReaderError("invalid_response", "invalid_response")
    if operation == "SearchTimeline":
        instructions = _path(payload, "data", "search_by_raw_query", "search_timeline",
                             "timeline", "instructions")
    elif operation == "UserTweets":
        instructions = _path(payload, "data", "user", "result", "timeline", "timeline",
                             "instructions")
        if instructions is None:
            instructions = _path(payload, "data", "user", "result", "timeline_v2",
                                 "timeline", "instructions")
    elif operation == "TweetResultByRestId":
        tweet = _path(payload, "data", "tweetResult", "result")
        if tweet is None:
            raise ReaderError("invalid_response", "invalid_response")
        instructions = [{"entries": [{"content": {"itemContent": {
            "tweet_results": {"result": tweet}}}}]}]
    else:
        raise ReaderError("policy_blocked", "unsafe_operation")
    if not isinstance(instructions, list) or len(instructions) > 100:
        raise ReaderError("invalid_response", "invalid_response")
    records, counts, seen = [], {}, set()

    def add(raw, promoted=False):
        if promoted:
            record, reason = None, "promoted_post"
        else:
            record, reason = _record(raw, observed_at, parse_tweet_result)
        if record and record["id"] in seen:
            record, reason = None, "duplicate_post"
        counts[reason] = counts.get(reason, 0) + 1
        if record:
            seen.add(record["id"])
            if len(records) < maximum:
                records.append(record)

    entry_count = 0
    for instruction in instructions:
        if not isinstance(instruction, dict):
            raise ReaderError("invalid_response", "invalid_response")
        entries = instruction.get("entries", instruction.get("moduleItems", []))
        if not isinstance(entries, list):
            raise ReaderError("invalid_response", "invalid_response")
        for entry in entries:
            entry_count += 1
            if entry_count > 200 or not isinstance(entry, dict):
                raise ReaderError("invalid_response", "invalid_response")
            content = entry.get("content", {})
            if not isinstance(content, dict):
                raise ReaderError("invalid_response", "invalid_response")
            item = content.get("itemContent", {})
            raw = _path(item, "tweet_results", "result")
            if raw is not None:
                add(raw, str(entry.get("entryId", "")).startswith("promoted-")
                    or bool(item.get("promotedMetadata")))
            nested = content.get("items", [])
            if not isinstance(nested, list) or len(nested) > 50:
                raise ReaderError("invalid_response", "invalid_response")
            for sub in nested:
                item = _path(sub, "item", "itemContent")
                raw = _path(item, "tweet_results", "result")
                if raw is not None:
                    add(raw, bool(item.get("promotedMetadata")))
    return records, counts


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ReaderError("policy_blocked", "unsafe_operation")


class PlainTransport:
    def __init__(self, request, credentials):
        self.maximum = request["max_requests"]
        self.timeout = min(12, request["timeout_seconds"])
        self.deadline = time.monotonic() + request["timeout_seconds"]
        self.credentials = credentials
        self.attempted, self.completed = 0, 0
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def json(self, url, *, method="GET", body=None, exa=False):
        p = urllib.parse.urlsplit(url)
        if exa:
            valid = (p.scheme == "https" and p.netloc == "mcp.exa.ai"
                     and p.path == "/mcp" and method == "POST" and isinstance(body, dict)
                     and body.get("method") == "tools/call"
                     and _path(body, "params", "name") == "web_search_advanced_exa")
        else:
            match = re.fullmatch(r"/i/api/graphql/[A-Za-z0-9_-]+/([A-Za-z]+)", p.path)
            operation = match[1] if match else ""
            valid = (p.scheme == "https" and p.netloc == "x.com"
                     and OPERATIONS.get(operation) == method)
            if method == "POST":
                variables = body.get("variables") if isinstance(body, dict) else None
                valid = (valid and set(body) == {"variables", "queryId", "features"}
                         and isinstance(variables, dict) and set(variables) == {
                             "rawQuery", "count", "querySource", "product"}
                         and variables.get("product") == "Latest"
                         and type(variables.get("count")) is int
                         and 1 <= variables["count"] <= 20)
        if not valid or self.attempted >= self.maximum:
            raise ReaderError("policy_blocked", "resource_limit" if valid else "unsafe_operation")
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise ReaderError("timeout", "timeout")
        self.attempted += 1
        headers = {"User-Agent": "XAutoposter-ReadOnly/1.6.3", "Accept": "application/json"}
        if exa:
            headers["Accept"] = "application/json, text/event-stream"
        else:
            # Only explicit user-provided session cookies go to exactly x.com.
            headers.update({"Cookie": "auth_token=" + self.credentials["TWITTER_AUTH_TOKEN"]
                            + "; ct0=" + self.credentials["TWITTER_CT0"],
                            "X-Csrf-Token": self.credentials["TWITTER_CT0"],
                            "Authorization": "Bearer " + self.credentials["public_bearer"]})
        data = None
        if body is not None:
            data = json.dumps(body, separators=(",", ":")).encode()
            headers["Content-Type"] = "application/json"
        try:
            addresses = socket.getaddrinfo(p.hostname, 443, type=socket.SOCK_STREAM)
            if not addresses or len(addresses) > 32 or any(
                    not ipaddress.ip_address(a[4][0]).is_global for a in addresses):
                raise ReaderError("policy_blocked", "unsafe_operation")
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            with self.opener.open(req, timeout=min(self.timeout, remaining)) as response:
                raw = response.read(MAX_BYTES + 1)
            self.completed += 1
        except urllib.error.HTTPError as error:
            if error.code == 429:
                raise ReaderError("rate_limited", "rate_limited") from None
            if error.code in (401, 403):
                raise ReaderError("unavailable", "authentication_failed") from None
            raise ReaderError("unavailable", "read_endpoint_unavailable") from None
        except (TimeoutError, socket.timeout):
            raise ReaderError("timeout", "timeout") from None
        except (OSError, urllib.error.URLError):
            raise ReaderError("unavailable", "network_error") from None
        if len(raw) > MAX_BYTES:
            raise ReaderError("invalid_response", "output_limit")
        if any(v.encode() in raw for k, v in self.credentials.items()
               if k.startswith("TWITTER_") and v):
            raise ReaderError("invalid_response", "invalid_response")
        try:
            text = raw.decode("utf-8")
            if exa and text.startswith("event:"):
                lines = [line[6:] for line in text.splitlines() if line.startswith("data: ")]
                if len(lines) != 1:
                    raise ValueError
                value = json.loads(lines[0])
            else:
                value = json.loads(text)
        except (ValueError, UnicodeError):
            raise ReaderError("invalid_response", "invalid_response") from None
        if not isinstance(value, dict):
            raise ReaderError("invalid_response", "invalid_response")
        if value.get("errors"):
            errors = value["errors"]
            if isinstance(errors, list) and any(isinstance(e, dict) and e.get("code") == 88
                                               for e in errors):
                raise ReaderError("rate_limited", "rate_limited")
            raise ReaderError("invalid_response", "invalid_response")
        return value


def _discover(request, transport):
    arguments = {"query": "site:x.com " + request["target"],
                 "numResults": request["max_results"], "type": "auto",
                 "includeDomains": ["x.com", "twitter.com"], "textMaxCharacters": 2500,
                 "enableSummary": False, "enableHighlights": False}
    payload = transport.json("https://mcp.exa.ai/mcp?tools=web_search_advanced_exa",
                             method="POST", exa=True, body={"jsonrpc": "2.0", "id": 1,
                             "method": "tools/call", "params": {
                                 "name": "web_search_advanced_exa", "arguments": arguments}})
    blocks = _path(payload, "result", "content")
    if (payload.get("error") or _path(payload, "result", "isError")
            or not isinstance(blocks, list) or len(blocks) != 1
            or not isinstance(blocks[0], dict) or blocks[0].get("type") != "text"):
        raise ReaderError("invalid_response", "invalid_response")
    try:
        indexed = json.loads(blocks[0]["text"])
    except (TypeError, KeyError, ValueError):
        # The officially documented empty-result text is a valid empty search.
        if str(blocks[0].get("text", "")).startswith("No search results found."):
            return []
        raise ReaderError("invalid_response", "invalid_response") from None
    rows = indexed.get("results") if isinstance(indexed, dict) else None
    if not isinstance(rows, list) or len(rows) > request["max_results"]:
        raise ReaderError("invalid_response", "invalid_response")
    discoveries = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("url"), str):
            continue
        p = urllib.parse.urlsplit(row["url"])
        match = re.fullmatch(r"/([A-Za-z0-9_]{1,15})/status/([1-9][0-9]{0,24})/?", p.path)
        if p.scheme != "https" or p.netloc not in {"x.com", "twitter.com"} or not match:
            continue
        # Metadata is from a third-party index, never certified X publication time.
        discoveries.append({"url": "https://x.com/" + match[1] + "/status/" + match[2],
                            "id": match[2], "indexed_title": str(row.get("title", ""))[:300],
                            "indexed_text": str(row.get("text", ""))[:2500],
                            "indexed_published_at": row.get("publishedDate")
                            if isinstance(row.get("publishedDate"), str) else None,
                            "source_backend": "Exa public web index",
                            "context_complete": False, "eligible_for_generation": False,
                            "reason": "index_discovery_only"})
    return discoveries


def execute(request):
    request = _validate(request)
    output = _result()
    transport = None
    try:
        if request["backend"] == "exa":
            transport = PlainTransport(request, {})
            output["discoveries"] = _discover(request, transport)
            output["actual_source"] = "Agent Reach / Exa public web index"
            output["reason"] = "index_discovery_only"
        else:
            credentials = {k: os.environ.get(k, "") for k in ("TWITTER_AUTH_TOKEN", "TWITTER_CT0")}
            if not all(credentials.values()):
                raise ReaderError("missing_credentials", "explicit_credentials_required")
            if any(not re.fullmatch(r"[A-Za-z0-9_-]{8,512}", v) for v in credentials.values()):
                raise ReaderError("missing_credentials", "invalid_explicit_credentials")
            try:
                installed = importlib.metadata.version("twitter-cli")
            except importlib.metadata.PackageNotFoundError:
                raise ReaderError("unavailable", "backend_not_installed") from None
            if installed != VERSION:
                raise ReaderError("policy_blocked", "unsupported_backend_version")
            distribution = importlib.metadata.distribution("twitter-cli")
            for name, expected in PURE_MODULE_HASHES.items():
                path = distribution.locate_file("twitter_cli/" + name)
                if (path.is_symlink() or hashlib.sha256(path.read_bytes()).hexdigest() != expected):
                    raise ReaderError("policy_blocked", "backend_contract_changed")
            # Import only these pure modules. auth/client/cli are deliberately absent.
            from twitter_cli.constants import BEARER_TOKEN
            from twitter_cli.graphql import FALLBACK_QUERY_IDS, FEATURES, _build_graphql_url
            from twitter_cli.parser import parse_tweet_result
            credentials["public_bearer"] = BEARER_TOKEN
            transport = PlainTransport(request, credentials)

            def read(operation, variables):
                query_id = FALLBACK_QUERY_IDS.get(operation)
                if not isinstance(query_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", query_id):
                    raise ReaderError("policy_blocked", "backend_contract_changed")
                if OPERATIONS[operation] == "POST":
                    return transport.json("https://x.com/i/api/graphql/" + query_id + "/" + operation,
                                          method="POST", body={"variables": variables,
                                          "queryId": query_id, "features": FEATURES})
                return transport.json(_build_graphql_url(query_id, operation, variables, FEATURES))

            def observed_read(operation, variables):
                payload = read(operation, variables)
                return operation, payload, datetime.now(UTC).isoformat(timespec="seconds")

            op, target, maximum = request["operation"], request["target"], request["max_results"]
            if op == "search":
                payloads = [observed_read("SearchTimeline", {
                    "rawQuery": target, "count": maximum, "querySource": "typed_query",
                    "product": "Latest"})]
            elif op == "user_posts":
                user = _path(read("UserByScreenName", {"screen_name": target,
                             "withSafetyModeUserFields": True}), "data", "user", "result")
                uid = user.get("rest_id") if isinstance(user, dict) else None
                if not isinstance(uid, str) or not ID.fullmatch(uid):
                    raise ReaderError("invalid_response", "invalid_response")
                payloads = [observed_read("UserTweets", {"userId": uid,
                    "count": maximum, "includePromotedContent": False,
                    "withQuickPromoteEligibilityTweetFields": False,
                    "withVoice": False, "withV2Timeline": True})]
            else:
                payloads = [observed_read("TweetResultByRestId", {
                    "tweetId": identifier, "withCommunity": False,
                    "includePromotedContent": False, "withVoice": False}) for identifier in target]
            for operation, payload, observed in payloads:
                rows, counts = normalize_payload(payload, operation, observed, maximum, parse_tweet_result)
                output["records"].extend(rows)
                for key, count in counts.items():
                    output["filter_counts"][key] = output["filter_counts"].get(key, 0) + count
            output["records"] = output["records"][:maximum]
    except ReaderError as error:
        output = _result(error.status, error.reason)
    except (ImportError, AttributeError, TypeError, KeyError, ValueError, OverflowError, RecursionError):
        output = _result("invalid_response", "invalid_response")
    except Exception:
        output = _result("unavailable", "network_error")
    if transport:
        output.update(requests_attempted=transport.attempted, requests_completed=transport.completed)
    return output


def main():
    try:
        _limits()
        raw = sys.stdin.buffer.read(20_001)
        if len(raw) > 20_000:
            raise ReaderError("policy_blocked", "resource_limit")
        output = execute(json.loads(raw))
    except ReaderError as error:
        output = _result(error.status, error.reason)
    except Exception:
        output = _result("invalid_response", "invalid_response")
    encoded = json.dumps(output, ensure_ascii=False, separators=(",", ":"))
    if len(encoded.encode()) > MAX_BYTES:
        encoded = json.dumps(_result("invalid_response", "output_limit"))
    # No raw exception, stderr or HTTP response body ever reaches stdout.
    print(encoded)


if __name__ == "__main__":
    main()
