"""Explicit Buffer identity checks; no metrics, inventory, publishing or schema writes.

Preview needs no configuration, credentials or database. Executed reads reserve
requests in the existing publishing ledger and may update its Buffer cooldown.
Only ``post --apply`` may bind an already registered analytics identity.
"""

import argparse
import json
import os
from pathlib import Path
import re
from urllib.parse import parse_qs, urlsplit

from .adaptive_runtime import PublisherAnalyticsStore, runtime_options
from .ai import BudgetExceeded
from .analytics import AnalyticsError, dated, digest, identifier, stamp, text_value, utcnow, x_id_from_url
from .analytics_providers import PublishingHeadroomLedger
from .buffer import Buffer
from .config import load, validate
from .database import Database
from .publication import matches_publication, publication_for, x_status_id
from .security import sensitive
from .transport import HTTP, RemoteError
from .util import normalize


HEADROOM = 10
CHANNEL_QUERY = """query($input: ChannelInput!) {
  channel(input:$input) { id organizationId service serviceId name isDisconnected isLocked }
}"""
POST_QUERY = """query($input: PostInput!) {
  post(input:$input) { id text channelId status externalLink sentAt
    metadata { __typename ... on TwitterPostMetadata { retweet { id url } } }
  }
}"""
_POST_SQL = ("SELECT id,status,buffer_id,text,text_hash,evidence_json,published_at "
             "FROM posts WHERE id=? AND status='published'")


class BootstrapError(ValueError):
    """Only fixed local reason codes; never provider text."""


def _xid(value, reason):
    try:
        return identifier(value)
    except AnalyticsError:
        raise BootstrapError(reason) from None


def _opaque_id(value):
    if (not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", value)
            or sensitive(value)):
        raise BootstrapError("invalid_local_or_buffer_identifier")
    return value


class _ReadTransport:
    def __init__(self, http, limit):
        self.http, self.limit, self.requests = http, limit, 0

    def json(self, url, **kwargs):
        if self.requests >= self.limit:
            raise BootstrapError("identity_request_limit")
        self.requests += 1
        return self.http.json(url, **kwargs)


def _connection(url):
    # Use the ordinary publishing adapter and existing schema only. Refuse a
    # missing SQLite file rather than allowing its constructor to create one.
    if not isinstance(url, str):
        raise BootstrapError("existing_publisher_database_required")
    parsed = urlsplit(url)
    if parsed.scheme in ("postgres", "postgresql"):
        if (not parsed.hostname or parsed.port == 6543 or parse_qs(parsed.query).get("sslmode")
                not in (["require"], ["verify-ca"], ["verify-full"])):
            raise BootstrapError("session_database_with_tls_required")
    elif url.startswith("sqlite:///"):
        path = Path(url.removeprefix("sqlite:///"))
        if path.is_symlink() or not path.is_file():
            raise BootstrapError("existing_publisher_database_required")
    else:
        raise BootstrapError("existing_publisher_database_required")
    return Database(url, initialize=False)


def _published(publisher, local_id, now, *, locked=False):
    rows = publisher.rows(_POST_SQL + (" FOR UPDATE" if locked and publisher.pg else ""), (local_id,))
    if len(rows) != 1:
        raise BootstrapError("known_published_post_required")
    row = rows[0]
    _opaque_id(row["buffer_id"])
    text_value(row["text"], 30000)
    if row["text_hash"] != digest(normalize(row["text"])) or dated(row["published_at"]) > now:
        raise BootstrapError("publisher_receipt_mismatch")
    evidence = json.loads(row["evidence_json"])
    if not isinstance(evidence, dict):
        raise BootstrapError("invalid_stored_publication")
    # Unpinned historical text retains its original non-quote representation;
    # this command never invents a native quote for a legacy receipt.
    wire = publication_for(row, legacy_if_unpinned=True)
    return row, wire


def _source_ids(local, wire):
    identities = {wire["quote_id"]} - {None}
    evidence = json.loads(local["evidence_json"])
    lines = set(local["text"].splitlines())
    for source in evidence.get("news", []):
        if isinstance(source, dict) and isinstance(source.get("url"), str) and source["url"] in lines:
            identity = x_status_id(source["url"])
            if identity:
                identities.add(identity)
    return identities


def _registration(row, local, wire, account, *, x_id=None):
    if (row["id"] != local["id"] or row["account_id"] != account
            or row["buffer_id"] != local["buffer_id"] or row["text"] != wire["text"]
            or row["text_hash"] != digest(wire["text"])
            or dated(row["published_at"]) != dated(local["published_at"])):
        raise BootstrapError("registered_publication_mismatch")
    if row["x_id"] is None:
        if row["identity_basis"] != "unresolved":
            raise BootstrapError("registered_identity_mismatch")
    else:
        _xid(row["x_id"], "registered_identity_mismatch")
        if (row["identity_basis"] not in ("buffer_receipt", "owner_csv")
                or row["x_id"] in _source_ids(local, wire)
                or x_id is not None and row["x_id"] != x_id):
            raise BootstrapError("registered_identity_mismatch")


class _CheckedBindingStore(PublisherAnalyticsStore):
    """Recheck under bind_identity's existing transaction/advisory lock."""

    def __init__(self, publisher, local, wire, account, x_id, now):
        super().__init__(publisher)
        self.publisher, self.local, self.wire = publisher, local, wire
        self.account, self.x_id, self.now, self.changed = account, x_id, now, False

    def post(self, local_id):
        local, wire = _published(self.publisher, local_id, self.now, locked=True)
        if local != self.local or wire != self.wire:
            raise BootstrapError("publisher_receipt_changed")
        rows = self.rows("SELECT * FROM analytics_posts WHERE id=?" +
                         (" FOR UPDATE" if self.postgres else ""), (local_id,))
        if len(rows) != 1:
            raise BootstrapError("known_registered_post_required")
        row = rows[0]
        _registration(row, local, wire, self.account, x_id=self.x_id)
        self.changed = row["x_id"] is None
        return row


def run(cfg, command, *, execute=False, apply=False, account=None, post_id=None,
        publisher=None, http=None, environ=None, clock=utcnow):
    """Return a bounded public result; injected transports/databases enable offline tests."""
    result = {"status": "blocked", "command": command if command in ("account", "post") else None,
              "executed": False, "applied": False, "buffer_requests": 0,
              "buffer_ledger_may_have_changed": False, "publishing_headroom_requests": HEADROOM}
    transport, owned = None, False
    failure = "identity_check_failed"
    try:
        if (command not in ("account", "post") or type(execute) is not bool or type(apply) is not bool
                or command == "account" and (apply or post_id is not None)
                or apply and not execute):
            raise BootstrapError("invalid_execution_or_apply_flags")
        if account is not None:
            account = _xid(account, "invalid_account_identifier")
        if command == "post":
            if account is None:
                raise BootstrapError("explicit_post_account_required")
            post_id = _opaque_id(post_id)
        if not execute:
            result.update(status="preview", maximum_buffer_requests=1 if command == "account" else 2)
            return result
        result["executed"] = True
        failure = "configuration_invalid"
        validate(cfg)
        environ = os.environ if environ is None else environ
        expected = [value for value in (runtime_options(cfg)["account_id"],
                    environ.get("ANALYTICS_ACCOUNT_ID"), account) if value not in (None, "")]
        expected = {_xid(value, "invalid_configured_account") for value in expected}
        if len(expected) > 1:
            raise BootstrapError("configured_account_mismatch")
        organization = _opaque_id(environ.get("BUFFER_ORGANIZATION_ID"))
        channel = _opaque_id(environ.get("BUFFER_CHANNEL_ID"))
        key = environ.get("BUFFER_API_KEY")
        if (not isinstance(key, str) or not 8 <= len(key) <= 8192
                or any(character.isspace() for character in key) or key in (organization, channel)):
            raise BootstrapError("buffer_credentials_required")
        failure = "publisher_database_unavailable"
        if publisher is None:
            publisher = _connection(environ.get("DATABASE_URL"))
            owned = True
        if publisher.one("SELECT MAX(version) AS v FROM schema_version") != {"v": 2}:
            raise BootstrapError("existing_publisher_schema_required")
        now = dated(clock())
        if command == "post":
            failure = "invalid_stored_publication"
            local, wire = _published(publisher, post_id, now)
            failure = "registered_analytics_identity_required"
            store = PublisherAnalyticsStore(publisher)
            if store.rows("SELECT version FROM analytics_meta") != [{"version": 1}]:
                raise BootstrapError("existing_analytics_schema_required")
            registered = store.post(post_id)
            _registration(registered, local, wire, account)
        transport = _ReadTransport(http or HTTP(timeout=cfg["buffer"]["request_timeout_seconds"]),
                                   1 if command == "account" else 2)
        client = Buffer(key, organization, channel, transport,
                        PublishingHeadroomLedger(publisher, HEADROOM), cfg, clock=clock)
        failure = "buffer_identity_read_failed"
        result["buffer_ledger_may_have_changed"] = True
        raw_channel = client.query(CHANNEL_QUERY, {"input": {"id": channel}}, now).get("channel")
        if (not isinstance(raw_channel, dict) or raw_channel.get("id") != channel
                or raw_channel.get("organizationId") != organization or raw_channel.get("service") != "twitter"
                or any(type(raw_channel.get(flag)) is not bool or raw_channel[flag]
                       for flag in ("isDisconnected", "isLocked"))):
            raise BootstrapError("buffer_channel_identity_mismatch")
        owner = _xid(raw_channel.get("serviceId"), "buffer_owner_identifier_invalid")
        if expected and owner not in expected:
            raise BootstrapError("buffer_account_mismatch")
        name = raw_channel.get("name")
        if (not isinstance(name, str) or not name.strip() or len(name) > 256
                or re.search(r"[\x00-\x1f\x7f]", name) or sensitive(name) or key in name):
            raise BootstrapError("buffer_channel_name_invalid")
        if command == "account":
            result.update(status="verified", account_id=owner, channel_name=name,
                          buffer_channel_id=channel, buffer_organization_id=organization)
            return result
        raw = client.query(POST_QUERY, {"input": {"id": local["buffer_id"]}}, now).get("post")
        if (not isinstance(raw, dict) or raw.get("id") != local["buffer_id"]
                or raw.get("channelId") != channel or raw.get("status") != "sent"
                or "metadata" not in raw or not matches_publication(raw, wire)
                or dated(raw.get("sentAt")) != dated(local["published_at"])):
            raise BootstrapError("buffer_publication_identity_mismatch")
        own_id = x_id_from_url(raw.get("externalLink"))
        if own_id in _source_ids(local, wire):
            raise BootstrapError("quoted_source_is_not_own_post")
        if wire["quote_id"]:
            quote = raw["metadata"]["retweet"]
            if x_status_id(quote.get("url")) != wire["quote_id"]:
                raise BootstrapError("buffer_quote_identity_mismatch")
        _registration(registered, local, wire, account, x_id=own_id)
        if apply:
            failure = "analytics_identity_binding_failed"
            binding = _CheckedBindingStore(publisher, local, wire, account, own_id, now)
            binding.bind_identity(post_id, account, own_id, "buffer_receipt")
            result["applied"] = binding.changed
        result.update(status=("bound" if result["applied"] else "already_bound") if apply else "verified",
                      account_id=owner, local_post_id=post_id, buffer_post_id=local["buffer_id"],
                      buffer_channel_id=channel, x_id=own_id,
                      x_url="https://x.com/i/web/status/" + own_id,
                      native_quote=bool(wire["quote_id"]), published_at=stamp(local["published_at"]),
                      verification_basis="buffer_receipt")
    except BootstrapError as error:
        result["reason"] = str(error)
    except BudgetExceeded:
        result["reason"] = "existing_buffer_budget_or_cooldown"
    except RemoteError:
        result["reason"] = "buffer_identity_read_failed"
    except Exception:
        result["reason"] = failure
    finally:
        if transport is not None:
            result["buffer_requests"] = transport.requests
        if owned:
            try:
                publisher.close()
            except Exception:
                # Reads/reservations and a committed binding remain completed
                # even if connection cleanup fails. Never erase their counts.
                result["cleanup_notice"] = "publisher_database_close_failed"
    return result


class _Arguments(argparse.ArgumentParser):
    def error(self, message):
        raise BootstrapError("invalid_arguments")


def main(argv=None):
    try:
        parser = _Arguments(description="Explicit account/post identity verification; executed reads use the Buffer ledger.")
        parser.add_argument("--config", default="config/settings.json")
        parser.add_argument("--execute", action="store_true")
        commands = parser.add_subparsers(dest="command", required=True)
        commands.add_parser("account").add_argument("--account")
        post = commands.add_parser("post")
        post.add_argument("--account", required=True)
        post.add_argument("--post-id", required=True)
        post.add_argument("--apply", action="store_true")
        args = parser.parse_args(argv)
        options = dict(execute=args.execute, apply=getattr(args, "apply", False),
                       account=args.account, post_id=getattr(args, "post_id", None))
        # Validate execution flags before reading even the configuration file.
        if options["apply"] and not args.execute:
            result = run(None, args.command, **options)
        else:
            cfg = load(args.config) if args.execute else None
            result = run(cfg, args.command, **options)
    except BootstrapError as error:
        result = {"status": "blocked", "reason": str(error), "buffer_requests": 0,
                  "buffer_ledger_may_have_changed": False}
    except Exception:
        result = {"status": "blocked", "reason": "configuration_invalid", "buffer_requests": 0,
                  "buffer_ledger_may_have_changed": False}
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if result["status"] != "blocked" else 1


if __name__ == "__main__":
    raise SystemExit(main())
