"""Immutable GitHub inbox snapshots feeding the existing, single publisher.

Repository data never carries authority, credentials, executable paths or a
publication time. Constructors do no DDL/network. Private GitHub bytes are
downloaded by blob SHA; Buffer receives separately verified hosted images.
"""

import base64
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import urllib.error
import urllib.request
import uuid
from datetime import timedelta

from .content_media import LocalMediaStore
from .delivery_receipts import read_receipt
from .security import sensitive
from .util import digest, iso, now_utc, parse_date, weighted_length

REPOSITORY = "lesanderst2of-hash/x-"
BRANCH = "postbox"
API = "https://api.github.com/repos/" + REPOSITORY
HEX = re.compile(r"[0-9a-f]{40}")
MAX_IMAGES = 4
MAX_ITEMS = 100
MAX_IMAGE_BYTES = 8_000_000
MAX_BATCH_BYTES = 40_000_000
ACTOR = re.compile(r"[A-Za-z0-9@._:+-]{1,128}")
UPDATE_REFS = (
    "mutation PostboxAdvance($input:UpdateRefsInput!){updateRefs(input:$input){clientMutationId}}"
)


class PostboxError(ValueError):
    def __init__(self, code, *, unknown=False):
        self.code, self.unknown = code, unknown
        super().__init__(code)


def encoded(value):
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )


def fingerprint(value):
    return digest(encoded(value))


def identifier(value):
    try:
        if str(uuid.UUID(value)) != value:
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise PostboxError("invalid_postbox_id") from None
    return value


def revision(value):
    if type(value) is not int or not 1 <= value <= 2147483647:
        raise PostboxError("invalid_postbox_revision")
    return value


def date(value):
    result = parse_date(value)
    if result is None:
        raise PostboxError("invalid_postbox_date")
    return result


def _json(raw):
    def pairs(items):
        value = {}
        for key, item in items:
            if key in value:
                raise ValueError
            value[key] = item
        return value

    try:
        return json.loads(
            raw,
            object_pairs_hook=pairs,
            parse_constant=lambda _: (_ for _ in ()).throw(ValueError()),
        )
    except (ValueError, UnicodeError, TypeError):
        raise PostboxError("postbox_invalid_json") from None


def _blob_hash(raw):
    return hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()


def _path(value):
    if (
        not isinstance(value, str)
        or len(value) > 300
        or not value.isascii()
        or not re.fullmatch(r"[A-Za-z0-9_.\-/]+", value)
        or PurePosixPath(value).is_absolute()
        or ".." in value.split("/")
        or PurePosixPath(value).as_posix() != value
    ):
        raise PostboxError("postbox_unsafe_path")
    return value


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        raise PostboxError("github_redirect_refused")


class _GuardedMedia:
    def __init__(self, transport, guard):
        self.transport, self.guard = transport, guard

    def send(self, *args, **kwargs):
        if self.guard() is False:
            raise PostboxError("postbox_paused")
        return self.transport.send(*args, **kwargs)


class GitHubClient:
    """Fixed official API/repository/branch; injected tokens never enter DTOs."""

    def __init__(self, token, *, transport=None, before_request=None):
        if not isinstance(token, str) or not token or len(token) > 1024 or re.search(r"\s", token):
            raise PostboxError("github_credentials_missing")
        self._token, self.transport, self.before_request = token, transport, before_request

    def request(self, method, path, payload=None, *, limit=3_000_000):
        if path not in ("", "/graphql") and (
            not path.startswith("/git/") or not re.fullmatch(r"/[A-Za-z0-9_/?=&.\-]+", path)
        ):
            raise PostboxError("github_path_refused")
        if path == "/graphql" and (method != "POST" or payload.get("query") != UPDATE_REFS):
            raise PostboxError("github_path_refused")
        if self.before_request and self.before_request() is False:
            raise PostboxError("postbox_paused")
        headers = {
            "Authorization": "Bearer " + self._token,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "x-central-postbox",
        }
        data = encoded(payload).encode() if payload is not None else None
        if data is not None:
            headers["Content-Type"] = "application/json"
        url = "https://api.github.com/graphql" if path == "/graphql" else API + path
        try:
            if self.transport:
                status, raw = self.transport(method, url, headers, data, limit)
            else:
                request = urllib.request.Request(url, data=data, headers=headers, method=method)
                with urllib.request.build_opener(_NoRedirect()).open(
                    request, timeout=30
                ) as response:
                    status, raw = response.status, response.read(limit + 1)
            if not isinstance(raw, bytes) or len(raw) > limit:
                raise PostboxError("github_response_too_large")
            if status not in (200, 201):
                if method != "GET" and status >= 500:
                    raise PostboxError("github_result_unknown", unknown=True)
                raise PostboxError(
                    "github_conflict" if status in (409, 422) else "github_request_rejected"
                )
            value = _json(raw)
            if not isinstance(value, dict):
                raise PostboxError("github_invalid_response")
            return value
        except urllib.error.HTTPError as error:
            if method != "GET" and error.code >= 500:
                raise PostboxError("github_result_unknown", unknown=True) from None
            raise PostboxError(
                "github_conflict" if error.code in (409, 422) else "github_request_rejected"
            ) from None
        except (TimeoutError, OSError):
            raise PostboxError(
                "github_result_unknown" if method != "GET" else "github_read_unavailable",
                unknown=method != "GET",
            ) from None

    def snapshot(self):
        ref = self.request("GET", "/git/ref/heads/" + BRANCH)
        commit = ref.get("object", {}).get("sha")
        if not HEX.fullmatch(commit or ""):
            raise PostboxError("github_invalid_response")
        return self.snapshot_at(commit)

    def snapshot_at(self, commit):
        if not HEX.fullmatch(commit or ""):
            raise PostboxError("github_invalid_response")
        record = self.request("GET", "/git/commits/" + commit)
        tree = record.get("tree", {}).get("sha")
        if record.get("sha") != commit or not HEX.fullmatch(tree or ""):
            raise PostboxError("github_invalid_response")
        result = self.request("GET", "/git/trees/" + tree + "?recursive=1")
        if (
            result.get("truncated") is not False
            or result.get("sha") != tree
            or not isinstance(result.get("tree"), list)
            or len(result["tree"]) > 5000
        ):
            raise PostboxError("github_incomplete_tree")
        files, total = {}, 0
        for item in result["tree"]:
            path = _path(item.get("path"))
            if item.get("type") == "tree" and item.get("mode") == "040000":
                continue
            if (
                path in files
                or not HEX.fullmatch(item.get("sha", ""))
                or item.get("type") != "blob"
                or item.get("mode") != "100644"
                or type(item.get("size")) is not int
                or not 0 <= item["size"] <= MAX_IMAGE_BYTES
            ):
                raise PostboxError("github_unsupported_tree_entry")
            total += item["size"]
            if total > MAX_BATCH_BYTES:
                raise PostboxError("postbox_batch_too_large")
            files[path] = {key: item[key] for key in ("sha", "size", "mode", "type")}
        return {"commit_sha": commit, "tree_sha": tree, "files": files}

    def blob(self, sha, max_bytes=MAX_IMAGE_BYTES):
        if (
            not HEX.fullmatch(sha or "")
            or type(max_bytes) is not int
            or not 0 < max_bytes <= MAX_IMAGE_BYTES
        ):
            raise PostboxError("github_invalid_blob")
        value = self.request("GET", "/git/blobs/" + sha, limit=max_bytes * 2 + 2000)
        try:
            if (
                value.get("sha") != sha
                or value.get("encoding") != "base64"
                or not isinstance(value.get("content"), str)
            ):
                raise ValueError
            raw = base64.b64decode(value["content"].replace("\n", ""), validate=True)
            if value.get("size") != len(raw) or len(raw) > max_bytes or _blob_hash(raw) != sha:
                raise ValueError
        except (ValueError, TypeError):
            raise PostboxError("github_blob_hash_mismatch") from None
        if raw.startswith(b"version https://git-lfs.github.com/spec/v1"):
            raise PostboxError("github_lfs_unsupported")
        return raw

    def prepare_removal(self, paths, expected_commit, operation_id):
        """Creates unreachable Git objects only. Caller persists commit before CAS."""
        identifier(operation_id)
        snapshot = self.snapshot()
        if snapshot["commit_sha"] != expected_commit:
            raise PostboxError("github_conflict")
        if (
            not paths
            or len(paths) > 6
            or any(_path(path) not in snapshot["files"] for path in paths)
        ):
            raise PostboxError("postbox_cleanup_invalid")
        tree = self.request(
            "POST",
            "/git/trees",
            {
                "base_tree": snapshot["tree_sha"],
                "tree": [
                    {"path": path, "mode": "100644", "type": "blob", "sha": None}
                    for path in sorted(paths)
                ],
            },
        )
        if not HEX.fullmatch(tree.get("sha", "")):
            raise PostboxError("github_invalid_response")
        commit = self.request(
            "POST",
            "/git/commits",
            {
                "message": "postbox cleanup " + operation_id,
                "tree": tree["sha"],
                "parents": [expected_commit],
            },
        )
        if not HEX.fullmatch(commit.get("sha", "")):
            raise PostboxError("github_invalid_response")
        return commit["sha"]

    def advance(self, expected_commit, new_commit):
        if not HEX.fullmatch(expected_commit or "") or not HEX.fullmatch(new_commit or ""):
            raise PostboxError("github_invalid_response")
        # Official updateRefs beforeOid is an actual compare-and-swap, including
        # a concurrent force-reset to an ancestor. REST force=false is not CAS.
        # https://docs.github.com/en/graphql/reference/git#updaterefs
        commit = self.request("GET", "/git/commits/" + new_commit)
        if commit.get("sha") != new_commit or [p.get("sha") for p in commit.get("parents", [])] != [
            expected_commit
        ]:
            raise PostboxError("postbox_cleanup_invalid")
        if self.snapshot()["commit_sha"] != expected_commit:
            raise PostboxError("github_conflict")
        repository = self.request("GET", "")
        node_id = repository.get("node_id")
        if (
            repository.get("full_name") != REPOSITORY
            or not isinstance(node_id, str)
            or not re.fullmatch(r"[A-Za-z0-9_=-]{1,200}", node_id)
        ):
            raise PostboxError("github_repository_mismatch")
        mutation_id = "postbox-" + new_commit
        value = self.request(
            "POST",
            "/graphql",
            {
                "query": UPDATE_REFS,
                "variables": {
                    "input": {
                        "repositoryId": node_id,
                        "clientMutationId": mutation_id,
                        "refUpdates": [
                            {
                                "name": "refs/heads/" + BRANCH,
                                "beforeOid": expected_commit,
                                "afterOid": new_commit,
                                "force": False,
                            }
                        ],
                    }
                },
            },
        )
        if value.get("errors"):
            if isinstance(value["errors"], list) and all(
                isinstance(error, dict) and error.get("type") == "UNPROCESSABLE"
                for error in value["errors"]
            ):
                raise PostboxError("github_conflict")
            raise PostboxError("github_result_unknown", unknown=True)
        if value.get("data", {}).get("updateRefs", {}).get("clientMutationId") != mutation_id:
            raise PostboxError("github_result_unknown", unknown=True)


def _configuration(control, cfg):
    current = control.config_state()
    if current["desired_version"] != current["applied_version"] or current["applied"] != cfg:
        raise PostboxError("configuration_not_applied")
    value = cfg.get("postbox")
    if (
        not isinstance(value, dict)
        or any(
            type(value.get(key)) is not bool
            for key in ("enabled", "auto_accept", "cleanup_after_upload")
        )
        or type(value.get("max_weighted_length")) is not int
        or not 1 <= value["max_weighted_length"] <= 280
    ):
        raise PostboxError("postbox_configuration_invalid")
    return current["applied_version"], value


def _target(value):
    if (
        not isinstance(value, dict)
        or set(value) != {"account_id", "channel_id"}
        or any(
            not isinstance(v, str) or not re.fullmatch(r"[A-Za-z0-9_@.:-]{1,160}", v)
            for v in value.values()
        )
    ):
        raise PostboxError("postbox_target_invalid")
    return value


class Store:
    def __init__(self, db, *, media_store=None, hosting=None, environ=None, guard=None, clock=None):
        self.db, self.media_store, self.hosting = db, media_store, hosting
        self.environ, self.guard = os.environ if environ is None else environ, guard
        self.clock = clock
        self.prefix = "xcontrol." if db.pg else ""
        self.core = "xautoposter." if db.pg else ""

    def table(self, name):
        if name not in ("items", "sync", "cleanup"):
            raise PostboxError("postbox_invalid_table")
        return self.prefix + "central_postbox_" + name

    def initialize_local(self):
        if self.db.pg:
            raise PostboxError("explicit_production_migration_required")
        raw = Path(__file__).with_name("central_content_schema.sql").read_text()
        self.db.conn.executescript(raw[raw.index("-- GitHub postbox") :])

    def _media(self):
        if self.media_store is None:
            self.media_store = LocalMediaStore(
                self.environ.get("CENTRAL_MEDIA_DIRECTORY", "/var/lib/xautoposter/media")
            )
        return self.media_store

    def _hosting(self):
        if self.hosting is None:
            from .central_media_delivery import HostedMediaClient

            self.hosting = HostedMediaClient(
                self.environ.get("CENTRAL_MEDIA_ORIGIN", ""),
                self.environ.get("CENTRAL_MEDIA_HMAC_SECRET", ""),
                enabled=self.environ.get("CENTRAL_MEDIA_ENABLED") == "true",
            )
        if (
            self.guard
            and hasattr(self.hosting, "transport")
            and not isinstance(self.hosting.transport, _GuardedMedia)
        ):
            self.hosting.transport = _GuardedMedia(self.hosting.transport, self.guard)
        return self.hosting

    def _row(self, post_id, version=None, *, lock=False):
        identifier(post_id)
        if version is not None:
            revision(version)
        row = self.db.one(
            f"SELECT * FROM {self.table('items')} WHERE post_id=?"
            + (" AND revision=?" if version is not None else " ORDER BY revision DESC LIMIT 1")
            + (" FOR UPDATE" if lock and self.db.pg else ""),
            (post_id, version) if version is not None else (post_id,),
        )
        if not row:
            raise PostboxError("postbox_item_not_found")
        material = {
            "manifest": _json(row["manifest_json"]),
            "files": _json(row["files_json"]),
            "text": row["text"],
        }
        if (
            fingerprint(material) != row["content_hash"]
            or material["manifest"]["revision"] != row["revision"]
        ):
            raise PostboxError("postbox_item_integrity_failed")
        return row

    def list(self, *, limit=50, before=None):
        if type(limit) is not int or not 1 <= limit <= 50:
            raise PostboxError("invalid_page")
        if before is not None:
            identifier(before)
        rows = self.db.rows(
            f"SELECT i.post_id FROM {self.table('items')} i WHERE "
            f"i.revision=(SELECT MAX(j.revision) FROM {self.table('items')} j WHERE j.post_id=i.post_id)"
            + (" AND i.post_id<?" if before else "")
            + " ORDER BY i.post_id DESC LIMIT ?",
            (before, limit) if before else (limit,),
        )
        return [self.detail(row["post_id"]) for row in rows]

    def detail(self, post_id, revision=None):
        row = self._row(post_id, revision)
        post = (
            self.db.one(
                f"SELECT id,status,due_at,buffer_id,published_at FROM {self.core}posts WHERE id=?",
                (row["core_post_id"],),
            )
            if row["core_post_id"]
            else None
        )
        cleanup = self.db.one(
            f"SELECT status,error_code,new_commit FROM {self.table('cleanup')} "
            "WHERE post_id=? AND revision=? ORDER BY attempt DESC LIMIT 1",
            (post_id, row["revision"]),
        )
        return {
            "id": post_id,
            "post_id": post_id,
            "revision": row["revision"],
            "status": row["status"],
            "text": row["text"],
            "content_hash": row["content_hash"],
            "source_commit": row["source_commit"],
            "source_path": row["source_path"],
            "images": _json(row["images_json"]),
            "hosted_images": _json(row["hosted_json"]) if row["hosted_json"] else [],
            "hosting_state": row["hosting_state"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "due_at": post["due_at"] if post else None,
            "remote_id": post["buffer_id"] if post else None,
            "publish_status": post["status"] if post else None,
            "published_at": post["published_at"] if post else None,
            "cleanup_status": cleanup["status"] if cleanup else "not_requested",
            "last_error": cleanup["error_code"]
            if cleanup
            else row["rejection_code"] or row["hosting_error"],
        }

    def ensure_hosted(self, post_id, version, now):
        """Persist an intent before uploading. Interrupted/unknown work never replays."""
        with self.db.transaction():
            row = self._row(post_id, version, lock=True)
            originals = _json(row["images_json"])
            if not originals:
                return []
            if row["hosting_state"] == "verified":
                hosted = _json(row["hosted_json"])
                self._check_images(originals, hosted)
                return hosted
            if row["hosting_state"] != "local" or row["status"] != "pending":
                raise PostboxError(
                    "postbox_hosting_requires_review",
                    unknown=row["hosting_state"] in ("running", "uncertain"),
                )
            self.db.execute(
                f"UPDATE {self.table('items')} SET hosting_state='running',updated_at=? "
                "WHERE post_id=? AND revision=?",
                (iso(now), post_id, version),
            )
        hosted = []
        manifest = _json(row["manifest_json"])
        try:
            for image in originals:
                if self.guard and self.guard() is False:
                    raise PostboxError("postbox_paused")
                asset = self._hosting().upload(
                    self._media(),
                    image["asset"],
                    expires_at=date(manifest["expires_at"]) + timedelta(hours=2),
                    now=now,
                )
                self._hosting().verify(
                    self._media(), asset, scheduled_for=date(manifest["expires_at"]), now=now
                )
                hosted.append({**image, "asset": asset})
            self._check_images(originals, hosted)
            self.db.execute(
                f"UPDATE {self.table('items')} SET hosting_state='verified',hosted_json=?,updated_at=? "
                "WHERE post_id=? AND revision=? AND hosting_state='running'",
                (encoded(hosted), iso(now), post_id, version),
            )
        except Exception as error:
            unknown = getattr(error, "unknown", False)
            self.db.execute(
                f"UPDATE {self.table('items')} SET hosting_state=?,hosted_json=?,hosting_error=?,updated_at=? "
                "WHERE post_id=? AND revision=? AND hosting_state='running'",
                (
                    "uncertain" if unknown else "failed",
                    encoded(hosted),
                    "postbox_media_unavailable",
                    iso(now),
                    post_id,
                    version,
                ),
            )
            raise PostboxError("postbox_media_unavailable", unknown=unknown) from None
        return hosted

    @staticmethod
    def _check_images(originals, hosted):
        from .central_media_delivery import media_fingerprint

        if len(originals) != len(hosted) or any(
            any(a[key] != b[key] for key in ("path", "alt_text", "source"))
            or media_fingerprint(a["asset"]) != media_fingerprint(b["asset"])
            for a, b in zip(originals, hosted)
        ):
            raise PostboxError("postbox_image_binding_invalid")

    def import_item(self, value, now):
        """Immutable revision; caller has already verified one commit's blobs."""
        post_id, version = value["manifest"]["post_id"], value["manifest"]["revision"]
        raw = {"manifest": value["manifest"], "files": value["files"], "text": value["text"]}
        content_hash = fingerprint(raw)
        previous = self.db.one(
            f"SELECT revision,content_hash FROM {self.table('items')} WHERE post_id=? "
            "ORDER BY revision DESC LIMIT 1",
            (post_id,),
        )
        if previous:
            if previous["revision"] > version:
                raise PostboxError("postbox_revision_regressed")
            if previous["revision"] == version:
                if previous["content_hash"] != content_hash:
                    raise PostboxError("postbox_revision_conflict")
                return False
        self.db.execute(
            f"INSERT INTO {self.table('items')}(post_id,revision,status,source_commit,source_tree,"
            "source_path,manifest_blob,body_blob,content_hash,text,manifest_json,files_json,images_json,"
            "created_at,imported_at,updated_at) VALUES(?,?,'pending',?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                post_id,
                version,
                value["commit"],
                value["tree"],
                "inbox/" + post_id,
                value["files"]["manifest.json"]["sha"],
                value["files"]["post.md"]["sha"],
                content_hash,
                value["text"],
                encoded(value["manifest"]),
                encoded(value["files"]),
                encoded(value["images"]),
                value["manifest"]["created_at"],
                iso(now),
                iso(now),
            ),
        )
        return True

    def _authority(
        self, row, owner, task_id, lease_token, kind, now, *, historical=False, config_version=None
    ):
        if not isinstance(owner, str) or not ACTOR.fullmatch(owner) or owner.startswith("system:"):
            raise PostboxError("postbox_owner_proof_required")
        identifier(task_id)
        if not historical:
            identifier(lease_token)
        payload = {"post_id": row["post_id"], "expected_revision": row["revision"]}
        proof = self.db.one(
            f"SELECT t.*,o.kind AS op_kind,o.request_hash,o.response_json,"
            f"a.actor AS audit_actor,a.kind AS audit_kind,a.operation_id,a.created_at AS audit_at "
            f"FROM {self.prefix}central_tasks t JOIN {self.prefix}central_audit a ON a.target_id=t.id "
            f"JOIN {self.prefix}central_operations o ON o.id=a.operation_id WHERE t.id=?"
            + (" FOR UPDATE OF t" if self.db.pg and not historical else ""),
            (task_id,),
        )
        if not proof:
            raise PostboxError("postbox_owner_proof_required")
        from .central_control import request_hash

        expected = request_hash(
            {
                "kind": kind,
                "payload": payload,
                "config_version": proof["config_version"],
                "max_attempts": proof["max_attempts"],
                "actor": owner,
            }
        )
        if (
            proof["kind"] != kind
            or proof["max_attempts"] != 1
            or config_version is not None
            and proof["config_version"] != config_version
            or not historical
            and (
                proof["status"] != "running"
                or proof["lease_token"] != lease_token
                or proof["cancel_requested"]
                or date(proof["lease_expires_at"]) <= now
            )
            or proof["actor"] != owner
            or proof["audit_actor"] != owner
            or proof["audit_kind"] not in (kind, "enqueue_task")
            or proof["op_kind"] != "enqueue_task"
            or _json(proof["payload_json"]) != payload
            or proof["request_hash"] != expected
            or _json(proof["response_json"])
            != {
                "operation_id": proof["operation_id"],
                "kind": "enqueue_task",
                "accepted": True,
                "task_id": task_id,
            }
        ):
            raise PostboxError("postbox_owner_proof_required")

    def accept(
        self,
        post_id,
        revision,
        *,
        target,
        owner,
        config_version,
        now,
        command_task_id=None,
        lease_token=None,
    ):
        from .central_control import Store as Control

        control = Control(self.db)
        state = control.config_state()
        actual_version, cfg = _configuration(control, state["applied"])
        if config_version != actual_version or not cfg["enabled"]:
            raise PostboxError("configuration_not_applied")
        _target(target)
        before = self._row(post_id, revision)
        manifest = _json(before["manifest_json"])
        if (
            date(manifest["expires_at"]) <= now
            or weighted_length(before["text"]) > cfg["max_weighted_length"]
        ):
            raise PostboxError("postbox_content_invalid")
        auto = owner == "system:postbox:" + str(config_version)
        if auto and (not cfg["auto_accept"] or not manifest["ready"]):
            raise PostboxError("postbox_auto_accept_disabled")
        if not auto:
            with self.db.transaction():
                self._authority(
                    before,
                    owner,
                    command_task_id,
                    lease_token,
                    "approve_postbox",
                    now,
                    config_version=config_version,
                )
        if before["status"] == "accepted":
            accepted = _json(before["accepted_json"])
            if accepted["target"] != target:
                raise PostboxError("postbox_target_changed")
            core = self.db.one(
                f"SELECT status FROM {self.core}posts WHERE id=?", (before["core_post_id"],)
            )
            return {
                "post_id": post_id,
                "revision": revision,
                "core_post_id": before["core_post_id"],
                "status": core["status"] if core else "unknown",
            }
        if before["status"] != "pending":
            raise PostboxError("postbox_item_not_pending")
        # Validate authority before any hosted upload; recheck under the final
        # transaction after all external reads/uploads have finished.
        images = self.ensure_hosted(post_id, revision, now)
        if self.clock:
            now = self.clock()
        with self.db.transaction():
            row = self._row(post_id, revision, lock=True)
            latest = self._row(post_id)
            if (
                latest["revision"] != revision
                or row["content_hash"] != before["content_hash"]
                or row["status"] != "pending"
            ):
                raise PostboxError("postbox_revision_conflict")
            current = control.config_state()
            if (
                current["applied_version"] != config_version
                or current["desired_version"] != config_version
                or current["applied"] != state["applied"]
            ):
                raise PostboxError("configuration_not_applied")
            if not auto:
                self._authority(
                    row,
                    owner,
                    command_task_id,
                    lease_token,
                    "approve_postbox",
                    now,
                    config_version=config_version,
                )
            previous = self.db.rows(
                f"SELECT core_post_id FROM {self.table('items')} WHERE post_id=? "
                "AND core_post_id IS NOT NULL",
                (post_id,),
            )
            for old in previous:
                core = self.db.one(
                    f"SELECT status FROM {self.core}posts WHERE id=?", (old["core_post_id"],)
                )
                if core and core["status"] not in ("cancelled", "rejected", "expired", "failed"):
                    raise PostboxError("postbox_previous_publication_exists")
            core_id = str(
                uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    "github-postbox:" + REPOSITORY + ":" + post_id + ":" + str(revision),
                )
            )
            approved = {
                "version": 1,
                "post_id": post_id,
                "revision": revision,
                "content_hash": row["content_hash"],
                "text_hash": digest(row["text"]),
                "source_commit": row["source_commit"],
                "owner": owner,
                "target": target,
                "config_version": config_version,
                "max_weighted_length": cfg["max_weighted_length"],
                "approved_at": iso(now),
                "command_task_id": command_task_id,
                "images": images,
            }
            self.db.execute(
                f"INSERT INTO {self.core}topics(id,label,created_at) VALUES(?,?,?)",
                (core_id, "GitHub inbox " + post_id, iso(now)),
            )
            try:
                self.db.execute(
                    f"INSERT INTO {self.core}posts(id,topic_id,text,text_hash,evidence_json,quality_score,value_score,"
                    "review_mode,generated_at,expires_at,status,run_id,updated_at) VALUES(?,?,?,?,?,NULL,NULL,'github_postbox',?,?,'ready',?,?)",
                    (
                        core_id,
                        core_id,
                        row["text"],
                        digest(row["text"]),
                        encoded({"github_postbox": approved}),
                        iso(now),
                        manifest["expires_at"],
                        "postbox:" + post_id + ":" + str(revision),
                        iso(now),
                    ),
                )
            except Exception:
                raise PostboxError("postbox_duplicate_or_conflict") from None
            self.db.execute(
                f"UPDATE {self.table('items')} SET status='accepted',accepted_json=?,core_post_id=?,updated_at=? "
                "WHERE post_id=? AND revision=? AND status='pending'",
                (encoded(approved), core_id, iso(now), post_id, revision),
            )
        return {
            "post_id": post_id,
            "revision": revision,
            "core_post_id": core_id,
            "status": "ready",
        }

    def reject(self, post_id, revision, *, owner, now, command_task_id=None, lease_token=None):
        with self.db.transaction():
            row = self._row(post_id, revision, lock=True)
            self._authority(row, owner, command_task_id, lease_token, "reject_postbox", now)
            if row["status"] not in ("pending", "rejected"):
                raise PostboxError("postbox_item_not_pending")
            self.db.execute(
                f"UPDATE {self.table('items')} SET status='rejected',rejection_code='owner_rejected',"
                "updated_at=? WHERE post_id=? AND revision=?",
                (iso(now), post_id, revision),
            )
        return {"post_id": post_id, "revision": revision, "status": "rejected"}


def _prepare(client, snapshot, post_id, cfg, store, now):
    prefix = "inbox/" + identifier(post_id) + "/"
    files = {
        name[len(prefix) :]: value
        for name, value in snapshot["files"].items()
        if name.startswith(prefix)
    }
    if not {"manifest.json", "post.md"} <= files.keys():
        raise PostboxError("postbox_incomplete_item")
    manifest = _json(client.blob(files["manifest.json"]["sha"], 16000))
    fields = {"version", "post_id", "revision", "created_at", "expires_at", "ready", "images"}
    if (
        not isinstance(manifest, dict)
        or set(manifest) != fields
        or manifest["version"] != 1
        or type(manifest["version"]) is not int
        or manifest["post_id"] != post_id
        or type(manifest["ready"]) is not bool
        or not isinstance(manifest["images"], list)
        or len(manifest["images"]) > MAX_IMAGES
    ):
        raise PostboxError("postbox_invalid_manifest")
    revision(manifest["revision"])
    if date(manifest["created_at"]) > now + timedelta(minutes=5) or not now < date(
        manifest["expires_at"]
    ) <= now + timedelta(days=28):
        raise PostboxError("postbox_content_expired")
    try:
        text = client.blob(files["post.md"]["sha"], 100000).decode("utf-8")
    except UnicodeError:
        raise PostboxError("postbox_invalid_text") from None
    if (
        not text.strip()
        or text.startswith("\ufeff")
        or "\0" in text
        or re.search(r"[\x01-\x08\x0b\x0c\x0e-\x1f\x7f]", text)
        or weighted_length(text) > cfg["max_weighted_length"]
        or sensitive(text)
    ):
        raise PostboxError("postbox_content_invalid")
    expected, images = {"manifest.json", "post.md"}, []
    for image in manifest["images"]:
        if (
            not isinstance(image, dict)
            or set(image) != {"path", "alt_text"}
            or not isinstance(image["alt_text"], str)
            or len(image["alt_text"]) > 1000
            or sensitive(image["alt_text"])
            or not re.fullmatch(
                r"images/[A-Za-z0-9][A-Za-z0-9_.-]{0,100}\.(?:png|jpg|jpeg|webp)", image["path"]
            )
            or image["path"] in expected
            or image["path"] not in files
        ):
            raise PostboxError("postbox_invalid_image")
        expected.add(image["path"])
        raw = client.blob(files[image["path"]]["sha"])
        asset = store._media().put(
            raw,
            source="owner_upload",
            rights_basis="owner_supplied_via_github",
            now=now,
            expires_at=date(manifest["expires_at"]) + timedelta(hours=2),
        )
        images.append(
            {
                "path": image["path"],
                "alt_text": image["alt_text"],
                "source": "user_supplied",
                "asset": asset,
            }
        )
    if set(files) != expected:
        raise PostboxError("postbox_unlisted_files")
    return {
        "manifest": manifest,
        "text": text,
        "files": files,
        "images": images,
        "commit": snapshot["commit_sha"],
        "tree": snapshot["tree_sha"],
    }


def _unchanged_snapshot(store, snapshot, post_id):
    """The latest immutable import is a durable proof of these exact Git blobs.

    Compare every path and all its metadata, not HEAD: unrelated commits may
    advance, and a force-reset may expose an older, now invalid revision. This
    deliberately does no hosting/approval work, including after an interrupted
    upload or when an unchanged item has since expired.
    """
    prefix = "inbox/" + identifier(post_id) + "/"
    try:
        row = store._row(post_id)
    except PostboxError as error:
        if error.code == "postbox_item_not_found":
            return False
        raise
    files = {
        name[len(prefix) :]: value
        for name, value in snapshot["files"].items()
        if name.startswith(prefix)
    }
    return files == _json(row["files_json"])


def sync(
    control,
    *,
    cfg,
    target,
    clock=now_utc,
    environ=None,
    client=None,
    cleanup_client=None,
    media_store=None,
    hosting=None,
    guard=None,
):
    """One bounded snapshot import. Only a newly imported successful batch cleans."""
    config_version, settings = _configuration(control, cfg)
    if not settings["enabled"]:
        return {
            "status": "disabled",
            "imported": 0,
            "accepted": 0,
            "cleanup": [],
            "provider_calls": 0,
        }
    _target(target)
    env = os.environ if environ is None else environ

    def allowed():
        if guard and guard() is False:
            raise PostboxError("lease_lost")
        if not control.side_effect_guard(
            module="postbox", action="collect", now=clock(), config_version=config_version
        ):
            raise PostboxError("postbox_paused")
        return True

    allowed()
    client = client or GitHubClient(env.get("GITHUB_POSTBOX_READ_TOKEN", ""))
    client.before_request = allowed
    if cleanup_client:
        cleanup_client.before_request = allowed
    store = Store(
        control.db,
        media_store=media_store,
        hosting=hosting,
        environ=env,
        guard=allowed,
        clock=clock,
    )
    identity, at = str(uuid.uuid4()), clock()
    control.db.execute(
        f"INSERT INTO {store.table('sync')}(id,status,imported_count,created_at) VALUES(?,'running',0,?)",
        (identity, iso(at)),
    )
    try:
        snapshot = client.snapshot()
        reconcile_cleanup(store, snapshot, now=clock())
        ids = sorted(
            {
                path.split("/")[1]
                for path in snapshot["files"]
                if path.startswith("inbox/") and len(path.split("/")) >= 3
            }
        )
        if len(ids) > MAX_ITEMS:
            raise PostboxError("postbox_batch_too_large")
        prepared = [
            _prepare(client, snapshot, post_id, settings, store, clock())
            for post_id in ids
            if not _unchanged_snapshot(store, snapshot, post_id)
        ]
        imported = []
        with control.db.transaction():
            for value in prepared:
                if store.import_item(value, clock()):
                    imported.append(value)
        accepted = 0
        for value in imported:
            if value["images"]:
                allowed()
                store.ensure_hosted(
                    value["manifest"]["post_id"], value["manifest"]["revision"], clock()
                )
            if settings["auto_accept"] and value["manifest"]["ready"]:
                allowed()
                store.accept(
                    value["manifest"]["post_id"],
                    value["manifest"]["revision"],
                    target=target,
                    owner="system:postbox:" + str(config_version),
                    config_version=config_version,
                    now=clock(),
                )
                accepted += 1
        cleanups = []
        if imported and settings["cleanup_after_upload"]:
            cleanups = cleanup_published(
                store, snapshot, cleanup_client, target=target, now=clock(), guard=allowed
            )
        control.db.execute(
            f"UPDATE {store.table('sync')} SET source_commit=?,source_tree=?,status='succeeded',"
            "imported_count=?,finished_at=? WHERE id=?",
            (snapshot["commit_sha"], snapshot["tree_sha"], len(imported), iso(clock()), identity),
        )
        return {
            "status": "succeeded",
            "sync_id": identity,
            "commit_sha": snapshot["commit_sha"],
            "imported": len(imported),
            "accepted": accepted,
            "cleanup": cleanups,
            "provider_calls": 0,
        }
    except Exception as error:
        code = error.code if isinstance(error, PostboxError) else "postbox_sync_failed"
        control.db.execute(
            f"UPDATE {store.table('sync')} SET status='failed',error_code=?,finished_at=? WHERE id=?",
            (code, iso(clock()), identity),
        )
        if isinstance(error, PostboxError):
            raise
        raise PostboxError(code) from None


def approval_reason(pipeline, post, now):
    try:
        marker = _json(post["evidence_json"])["github_postbox"]
        store = Store(pipeline.db)
        row = store._row(marker["post_id"], marker["revision"])
        manifest = _json(row["manifest_json"])
        target = {
            "account_id": getattr(pipeline.publisher, "_x_account_id", None),
            "channel_id": getattr(pipeline.publisher, "channel", None),
        }
        from .central_control import Store as Control

        config = Control(pipeline.db).config_state()
        settings = config["applied"]["postbox"]
        source = Control(pipeline.db).config_version(marker["config_version"])["value"]["postbox"]
        if marker["owner"].startswith("system:"):
            if (
                marker["owner"] != "system:postbox:" + str(marker["config_version"])
                or not source["enabled"]
                or not source["auto_accept"]
                or not manifest["ready"]
            ):
                return "postbox_approval_invalid"
        else:
            store._authority(
                row,
                marker["owner"],
                marker["command_task_id"],
                None,
                "approve_postbox",
                now,
                historical=True,
                config_version=marker["config_version"],
            )
        original_images = _json(row["images_json"])
        from .central_media_delivery import media_fingerprint

        if len(original_images) != len(marker["images"]) or any(
            any(a[key] != b[key] for key in ("path", "alt_text", "source"))
            or media_fingerprint(a["asset"]) != media_fingerprint(b["asset"])
            for a, b in zip(original_images, marker["images"])
        ):
            return "postbox_approval_invalid"
        if (
            post.get("review_mode") != "github_postbox"
            or row["status"] != "accepted"
            or row["core_post_id"] != post["id"]
            or _json(row["accepted_json"]) != marker
            or marker["content_hash"] != row["content_hash"]
            or marker["text_hash"] != digest(row["text"])
            or marker["source_commit"] != row["source_commit"]
            or marker["target"] != target
            or row["text"] != post["text"]
            or post["text_hash"] != digest(row["text"])
            or post["expires_at"] != manifest["expires_at"]
            or date(manifest["expires_at"]) <= now
            or not settings["enabled"]
            or config["applied_version"] != config["desired_version"]
            or source["max_weighted_length"] != marker["max_weighted_length"]
            or settings["max_weighted_length"] != marker["max_weighted_length"]
            or weighted_length(row["text"]) > settings["max_weighted_length"]
        ):
            return "postbox_approval_invalid"
        return None
    except Exception:
        return "postbox_approval_unavailable"


def delivery_assets(db, post, due, now, *, environ=None, media_store=None, hosting=None):
    marker = _json(post["evidence_json"])["github_postbox"]
    store = Store(db, environ=environ, media_store=media_store, hosting=hosting)
    row = store._row(marker["post_id"], marker["revision"])
    if _json(row["accepted_json"]) != marker or row["core_post_id"] != post["id"]:
        raise PostboxError("postbox_approval_invalid")
    result = []
    for image in marker["images"]:
        store._hosting().verify(store._media(), image["asset"], scheduled_for=due, now=now)
        result.append(
            {"type": "image", "url": image["asset"]["public_url"], "alt_text": image["alt_text"]}
        )
    return result


def reconcile_cleanup(store, snapshot, *, now):
    rows = store.db.rows(
        f"SELECT id,new_commit,paths_json FROM {store.table('cleanup')} "
        "WHERE status IN ('pending','uncertain') AND new_commit IS NOT NULL"
    )
    for row in rows:
        paths = _json(row["paths_json"])
        if snapshot["commit_sha"] == row["new_commit"] and all(
            path not in snapshot["files"] for path in paths
        ):
            store.db.execute(
                f"UPDATE {store.table('cleanup')} SET status='succeeded',error_code=NULL,updated_at=? WHERE id=?",
                (iso(now), row["id"]),
            )


def _publication_receipt(row, marker, post, now):
    receipt = read_receipt(post, marker["target"]["account_id"], now=now)
    if not receipt or receipt["channel_id"] != marker["target"]["channel_id"]:
        return None
    return {
        "core_post_id": row["core_post_id"],
        "post_id": row["post_id"],
        "revision": row["revision"],
        "content_hash": row["content_hash"],
        "buffer_id": post["buffer_id"],
        "published_at": post["published_at"],
        "target": marker["target"],
        "delivery_receipt_hash": fingerprint(receipt),
    }


def cleanup_published(store, snapshot, client, *, target, now, guard=None):
    """Never delete from DB. Each Git ref mutation has one durable intent/receipt."""
    results = []
    rows = store.db.rows(
        f"SELECT post_id,revision FROM {store.table('items')} WHERE status='accepted' ORDER BY post_id,revision"
    )
    for candidate in rows:
        row = store._row(candidate["post_id"], candidate["revision"])
        marker = _json(row["accepted_json"])
        post = store.db.one(f"SELECT * FROM {store.core}posts WHERE id=?", (row["core_post_id"],))
        if (
            not post
            or post["status"] != "published"
            or not post["published_at"]
            or not post["buffer_id"]
            or date(post["published_at"]) > now
            or marker["target"] != target
            or _json(post["evidence_json"]).get("github_postbox") != marker
            or post["text"] != row["text"]
        ):
            continue
        publication = _publication_receipt(row, marker, post, now)
        if publication is None:
            continue
        paths = {
            row["source_path"] + "/" + name: value
            for name, value in _json(row["files_json"]).items()
        }
        if any(snapshot["files"].get(path) != value for path, value in paths.items()):
            continue
        own_image_shas = {value["sha"] for path, value in paths.items() if "/images/" in path}
        if any(
            value["sha"] in own_image_shas
            for path, value in snapshot["files"].items()
            if path not in paths
        ):
            continue
        previous = store.db.one(
            f"SELECT * FROM {store.table('cleanup')} WHERE post_id=? AND revision=? "
            "ORDER BY attempt DESC LIMIT 1",
            (row["post_id"], row["revision"]),
        )
        if previous and previous["status"] in ("pending", "uncertain", "succeeded"):
            if previous["status"] in ("pending", "uncertain") and previous["new_commit"] and client:
                # Read-only reconciliation. Unknown mutations are never replayed.
                actual = client.snapshot()
                if actual["commit_sha"] == previous["new_commit"]:
                    store.db.execute(
                        f"UPDATE {store.table('cleanup')} SET status='succeeded',error_code=NULL,updated_at=? WHERE id=?",
                        (iso(now), previous["id"]),
                    )
            results.append({"id": previous["id"], "state": "existing_receipt"})
            continue
        identity = str(uuid.uuid4())
        store.db.execute(
            f"INSERT INTO {store.table('cleanup')}(id,post_id,revision,attempt,expected_commit,paths_json,publication_json,status,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,'pending',?,?)",
            (
                identity,
                row["post_id"],
                row["revision"],
                previous["attempt"] + 1 if previous else 1,
                snapshot["commit_sha"],
                encoded(paths),
                encoded(publication),
                iso(now),
                iso(now),
            ),
        )
        if client is None:
            status, code = "unavailable", "github_cleanup_credentials_missing"
        else:
            try:
                if guard and guard() is False:
                    raise PostboxError("postbox_paused")
                proposed = client.prepare_removal(list(paths), snapshot["commit_sha"], identity)
                store.db.execute(
                    f"UPDATE {store.table('cleanup')} SET new_commit=?,updated_at=? WHERE id=?",
                    (proposed, iso(now), identity),
                )
                if guard and guard() is False:
                    raise PostboxError("postbox_paused")
                actual_post = store.db.one(
                    f"SELECT * FROM {store.core}posts WHERE id=?", (row["core_post_id"],)
                )
                if (
                    not actual_post
                    or actual_post["status"] != "published"
                    or _publication_receipt(row, marker, actual_post, now) != publication
                    or _json(actual_post["evidence_json"]).get("github_postbox") != marker
                ):
                    raise PostboxError("postbox_cleanup_invalid")
                client.advance(snapshot["commit_sha"], proposed)
                observed = client.snapshot()
                if observed["commit_sha"] != proposed:
                    raise PostboxError("github_result_unknown", unknown=True)
                status, code = "succeeded", None
                snapshot = observed
            except Exception as error:
                status = (
                    "uncertain"
                    if getattr(error, "unknown", False)
                    else "conflict"
                    if getattr(error, "code", "") == "github_conflict"
                    else "unavailable"
                )
                code = (
                    "github_result_unknown"
                    if status == "uncertain"
                    else "github_conflict"
                    if status == "conflict"
                    else "github_cleanup_unavailable"
                )
        store.db.execute(
            f"UPDATE {store.table('cleanup')} SET status=?,error_code=?,updated_at=? WHERE id=?",
            (status, code, iso(now), identity),
        )
        results.append({"id": identity, "state": status, "error_code": code})
    return results
