"""Owner-commanded Buffer rescheduling and cancellation with durable receipts.

Contract checked 2026-10-26:
https://developers.buffer.com/reference (EditPostInput, DeletePostInput,
PostActionSuccess, DeletePostSuccess, PostAction, PostStatus)
https://developers.buffer.com/guides/error-handling.html

Buffer exposes no expected-version/CAS input for these mutations. A fresh exact
fingerprint prevents knowingly overwriting drift, but cannot make a simultaneous
edit in Buffer atomic. Successful writes need independent readback. No unknown
mutation is replayed, including after a crash between the request and receipt.
Only due_at edits are enabled: changing text/media needs a new content approval.
Rescheduling is limited to approved text/native quotes. Media and threads lack a
verified local-to-remote asset binding and return capability_unavailable.
Cancellation has one controlled recovery exception: an owner command confirmed
after the current publication/global pause may retract that specific schedule.
It does not recall an in-flight request or cancel other already accepted posts.
"""

import hashlib
import json
import re
import uuid
from datetime import UTC, timedelta

from .ai import BudgetExceeded
from .buffer import DefinitiveRejection
from .central_control import Store as ControlStore, identity, request_hash
from .publication import matches_publication, publication_for
from .transport import RemoteError
from .util import iso, now_utc, parse_date


ASSET_FIELDS = "id mimeType type source"
POST_FIELDS = (
    "id text channelId status dueAt updatedAt createdAt sentAt externalLink "
    "schedulingType shareMode allowedActions "
    "assets { " + ASSET_FIELDS + " } "
    "metadata { __typename ... on TwitterPostMetadata { "
    "type isAiGenerated retweet { id url } threadCount thread { text assets { "
    + ASSET_FIELDS + " } } } }"
)
READ = "query($input:PostInput!){post(input:$input){" + POST_FIELDS + "}}"
EDIT = ("mutation($input:EditPostInput!){editPost(input:$input){__typename "
        "... on PostActionSuccess {post{" + POST_FIELDS + "}} ... on MutationError {message}}}")
DELETE = ("mutation($input:DeletePostInput!){deletePost(input:$input){__typename "
          "... on DeletePostSuccess {id} ... on MutationError {message}}}")
KINDS = frozenset({"edit_remote", "cancel_remote"})
KNOWN_REJECTIONS = frozenset({"InvalidInputError", "UnauthorizedError", "NotFoundError", "LimitReachedError"})
COMPARE_LIMITATION = "optimistic_preflight_no_remote_cas"


class RemoteOperationError(ValueError):
    def __init__(self, code, *, uncertain=False, receipt=None):
        super().__init__(code)
        self.code, self.uncertain = code, uncertain
        self.receipt = receipt or {}


def _encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _hash(value):
    return hashlib.sha256(_encoded(value).encode()).hexdigest()


def _id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9:_-]{1,128}", value):
        raise RemoteOperationError("remote_identifier_invalid")
    return value


def _time(value, *, nullable=False):
    if value is None and nullable:
        return None
    parsed = parse_date(value)
    if parsed is None:
        raise RemoteOperationError("remote_snapshot_invalid")
    return parsed.astimezone(UTC).isoformat()


def _assets(items):
    if not isinstance(items, list) or len(items) > 20:
        raise RemoteOperationError("remote_snapshot_invalid")
    result = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("mimeType"), str) or not isinstance(item.get("type"), str):
            raise RemoteOperationError("remote_snapshot_invalid")
        # Stable Buffer asset IDs are preferred; source is retained when an asset
        # has no ID. No source URL is fetched or exposed in the compact receipt.
        asset_id = item.get("id")
        source = item.get("source")
        if asset_id is not None:
            _id(asset_id)
        elif not isinstance(source, str) or not source or len(source) > 4096:
            raise RemoteOperationError("remote_snapshot_invalid")
        result.append({"id": asset_id, "mime_type": item["mimeType"], "type": item["type"],
                       "source_without_id": source if asset_id is None else None})
    return result


def canonical_remote(post):
    """A complete selected presentation/version fingerprint; never a list summary."""
    if (not isinstance(post, dict) or not isinstance(post.get("text"), str) or len(post["text"]) > 100000
            or post.get("status") not in {"draft", "error", "needs_approval", "scheduled", "sending", "sent"}
            or post.get("schedulingType") not in {"automatic", "notification"}
            or not isinstance(post.get("shareMode"), str)
            or not isinstance(post.get("allowedActions"), list)
            or any(not isinstance(action, str) for action in post["allowedActions"])):
        raise RemoteOperationError("remote_snapshot_invalid")
    metadata = post.get("metadata")
    if metadata is not None:
        if not isinstance(metadata, dict) or metadata.get("__typename") != "TwitterPostMetadata":
            raise RemoteOperationError("remote_snapshot_invalid")
        count, thread = metadata.get("threadCount"), metadata.get("thread")
        if (type(count) is not int or not 0 <= count <= 100 or not isinstance(thread, list)
                or len(thread) != count or not isinstance(metadata.get("type"), str)
                or type(metadata.get("isAiGenerated")) is not bool):
            raise RemoteOperationError("remote_snapshot_invalid")
        quote = metadata.get("retweet")
        if quote is not None and (not isinstance(quote, dict) or not isinstance(quote.get("url"), str)):
            raise RemoteOperationError("remote_snapshot_invalid")
        replies = []
        for reply in thread:
            if not isinstance(reply, dict) or not isinstance(reply.get("text"), str):
                raise RemoteOperationError("remote_snapshot_invalid")
            replies.append({"text": reply["text"], "assets": _assets(reply.get("assets"))})
        metadata = {"type": metadata["type"], "is_ai_generated": metadata["isAiGenerated"],
                    "quote": {"id": _id(quote.get("id")), "url": quote["url"]} if quote else None,
                    "thread_count": count, "thread": replies}
    return {"id": _id(post.get("id")), "channel_id": _id(post.get("channelId")),
            "text": post["text"], "status": post["status"],
            "due_at": _time(post.get("dueAt"), nullable=True),
            "updated_at": _time(post.get("updatedAt")), "created_at": _time(post.get("createdAt")),
            "sent_at": _time(post.get("sentAt"), nullable=True), "external_link": post.get("externalLink"),
            "scheduling_type": post["schedulingType"], "share_mode": post["shareMode"],
            "allowed_actions": sorted(set(post["allowedActions"])), "assets": _assets(post.get("assets")),
            "metadata": metadata}


def remote_fingerprint(post):
    return _hash(canonical_remote(post))


def remote_summary(post):
    value = canonical_remote(post)
    return {"id": value["id"], "channel_id": value["channel_id"], "status": value["status"],
            "due_at": value["due_at"], "updated_at": value["updated_at"],
            "text_sha256": hashlib.sha256(value["text"].encode()).hexdigest(),
            "assets_fingerprint": _hash(value["assets"]), "metadata_fingerprint": _hash(value["metadata"]),
            "fingerprint": _hash(value), "remote_compare": COMPARE_LIMITATION}


class RemoteManager:
    def __init__(self, pipeline, task, clock=now_utc):
        self.pipeline, self.db, self.api, self.task, self.clock = pipeline, pipeline.db, pipeline.publisher, task, clock
        self.control = ControlStore(self.db)
        self.core = "xautoposter." if self.db.pg else ""

    def inspect(self, remote_id):
        """Read-only, compact result suitable for owner confirmation and task receipts."""
        post = self._read(_id(remote_id))
        if post is None:
            raise RemoteOperationError("remote_post_unavailable")
        return {"remote": remote_summary(post), "fingerprint": remote_fingerprint(post),
                "observed_at": iso(self.clock())}

    def _read(self, remote_id):
        data = self.api.query(READ, {"input": {"id": remote_id}}, self.clock())
        if not isinstance(data, dict) or data.get("errors") or "post" not in data:
            raise RemoteOperationError("remote_readback_unconfirmed")
        post = data["post"]
        if post is not None:
            canonical_remote(post)
            if post["id"] != remote_id:
                raise RemoteOperationError("remote_snapshot_invalid")
        return post

    def _guard(self, kind, payload, *, lease=True):
        """The immutable operator-created task/audit tuple is the owner proof."""
        try:
            identity(self.task["id"])
            identity(self.task["lease_token"])
        except (KeyError, ValueError):
            raise RemoteOperationError("owner_command_required") from None
        row = self.db.one(f'SELECT * FROM {self.control.table("tasks")} WHERE id=?', (self.task['id'],))
        if (not row or row['kind'] != kind or row['actor'] != self.task.get('actor')
                or not isinstance(row['actor'], str) or not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', row['actor'])
                or json.loads(row['payload_json']) != payload):
            raise RemoteOperationError("owner_command_required")
        proof = self.db.one(f'SELECT a.actor,a.kind,o.kind AS operation_kind,o.request_hash,o.response_json '
            f'FROM {self.control.table("audit")} a JOIN {self.control.table("operations")} o '
            'ON o.id=a.operation_id WHERE a.target_id=? AND a.kind=? ORDER BY a.created_at LIMIT 1',
            (row['id'], kind))
        expected = request_hash({'kind': kind, 'payload': payload, 'config_version': row['config_version'],
                                 'max_attempts': row['max_attempts'], 'actor': row['actor']})
        if (not proof or proof['actor'] != row['actor'] or proof['operation_kind'] != 'enqueue_task'
                or proof['request_hash'] != expected or json.loads(proof['response_json']).get('task_id') != row['id']):
            raise RemoteOperationError("owner_command_required")
        if lease and (row['status'] != 'running' or row['lease_token'] != self.task['lease_token']
                or row['cancel_requested'] or parse_date(row['lease_expires_at']) is None
                or parse_date(row['lease_expires_at']) <= self.clock()):
            raise RemoteOperationError("lease_lost")
        if lease and kind == 'cancel_remote':
            self._cancel_reconfirmation(row)
        return row

    def _cancel_reconfirmation(self, task):
        """Only a new owner-confirmed withdrawal may cross a current stop.

        This is deliberately narrower than the ordinary publication gate. The
        human task proof and lease have already been checked; both durable stop
        controls must still be readable, including when neither is paused.
        """
        try:
            publication = self.db.one(f'SELECT desired_paused,updated_at FROM '
                                      f'{self.control.table("control")} WHERE id=1')
            global_state = self.db.one(f'SELECT desired_paused,updated_at FROM '
                                       f'{self.control.table("switches")} WHERE module=\'global\'')
            created = parse_date(task['created_at'])
            if created is None or not publication or not global_state:
                raise RemoteOperationError('central_control_unavailable')
            for state in (publication, global_state):
                updated = parse_date(state['updated_at'])
                if state['desired_paused'] not in (0, 1) or updated is None:
                    raise RemoteOperationError('central_control_unavailable')
                if state['desired_paused'] and created < updated:
                    raise RemoteOperationError('owner_reconfirmation_required')
        except RemoteOperationError:
            raise
        except Exception:
            raise RemoteOperationError('central_control_unavailable') from None

    def _payload(self, kind, payload):
        required = {'post_id', 'remote_id', 'expected_remote_fingerprint', 'account_id', 'channel_id'}
        if kind == 'edit_remote':
            required.add('patch')
        if kind not in KINDS or not isinstance(payload, dict) or set(payload) != required:
            raise RemoteOperationError("remote_command_invalid")
        identity(payload['post_id'])
        for key in ('remote_id', 'account_id', 'channel_id'):
            _id(payload[key])
        if not re.fullmatch(r'[a-f0-9]{64}', str(payload['expected_remote_fingerprint'])):
            raise RemoteOperationError("remote_command_invalid")
        if kind == 'edit_remote':
            patch = payload['patch']
            if not isinstance(patch, dict) or set(patch) != {'due_at'} or parse_date(patch['due_at']) is None:
                raise RemoteOperationError("remote_content_edit_requires_review")
        return _hash(payload)

    def _event_id(self, name):
        return str(uuid.uuid5(uuid.UUID(self.task['id']), 'central-remote:' + name))

    def _previous(self, payload_hash):
        started = self.db.one(f'SELECT message FROM {self.core}events WHERE id=?', (self._event_id('started'),))
        if not started:
            return None
        value = json.loads(started['message'])
        if value.get('payload_hash') != payload_hash:
            raise RemoteOperationError('remote_command_invalid')
        finished = self.db.one(f'SELECT message FROM {self.core}events WHERE id=?', (self._event_id('finished'),))
        if not finished:
            raise RemoteOperationError('external_result_unknown', uncertain=True)
        result = json.loads(finished['message'])
        if result.get('status') != 'confirmed':
            raise RemoteOperationError(result.get('error_code', 'external_result_unknown'),
                                       uncertain=result.get('status') != 'rejected', receipt=result)
        return result

    def _event(self, name, value):
        if len(_encoded(value).encode()) > 4000:
            raise RemoteOperationError('remote_receipt_invalid')
        return self.db.execute(f'INSERT INTO {self.core}events(id,created_at,severity,event_type,message) '
            'VALUES(?,?,?,?,?) ON CONFLICT DO NOTHING', (self._event_id(name), iso(self.clock()), 'info',
            'central_remote_' + name, _encoded(value))).rowcount

    def _channel(self, snapshot, payload):
        channel = snapshot.get('channel') if isinstance(snapshot, dict) else None
        if (not isinstance(channel, dict) or channel.get('id') != payload['channel_id']
                or channel.get('serviceId') != payload['account_id'] or channel.get('service') != 'twitter'
                or channel.get('organizationId') != self.api.organization
                or type(channel.get('isDisconnected')) is not bool or channel['isDisconnected']
                or type(channel.get('isLocked')) is not bool or channel['isLocked']
                or not isinstance(snapshot.get('queue'), list) or not isinstance(snapshot.get('posts'), list)):
            raise RemoteOperationError('remote_target_mismatch')
        for collection in ('queue', 'posts'):
            if any(not isinstance(post, dict) or post.get('channelId') != payload['channel_id'] for post in snapshot[collection]):
                raise RemoteOperationError('remote_snapshot_invalid')

    def _local(self, payload):
        local = self.db.one(f'SELECT p.*,t.label AS topic_label FROM {self.core}posts p '
                            f'JOIN {self.core}topics t ON t.id=p.topic_id WHERE p.id=?', (payload['post_id'],))
        if not local or local['buffer_id'] != payload['remote_id'] or local['status'] != 'queued':
            raise RemoteOperationError('local_remote_mapping_changed')
        return local

    def _edit_content_guard(self, local, remote):
        """A schedule change must retain the currently approved presentation."""
        try:
            evidence = json.loads(local['evidence_json'])
            if not isinstance(evidence, dict):
                raise ValueError('invalid evidence')
            expected = publication_for(local, legacy_if_unpinned=True)
        except Exception:
            raise RemoteOperationError('local_publication_invalid') from None
        if not matches_publication(remote, expected):
            raise RemoteOperationError('remote_publication_conflict')
        central = evidence.get('central_review')
        metadata = remote.get('metadata') or {}
        if (evidence.get('media') or evidence.get('attachment_intent')
                or isinstance(central, dict) and central.get('media')
                or remote['assets'] or metadata.get('threadCount')):
            # Buffer asset IDs/source URLs do not prove identity against the
            # approved pixel hash. Omit-only edit semantics cannot fix that gap.
            raise RemoteOperationError('capability_unavailable')
        if 'central_review' in evidence:
            from .central_content import approval_reason
            if approval_reason(self.pipeline, local, self.clock()):
                raise RemoteOperationError('central_approval_unavailable')

    def _failure(self, code, payload, before, *, uncertain):
        result = {'version': 1, 'task_id': self.task['id'], 'post_id': payload['post_id'],
                  'remote_id': payload['remote_id'], 'status': 'unknown' if uncertain else 'rejected',
                  'error_code': code, 'before_fingerprint': remote_fingerprint(before),
                  'observed_at': iso(self.clock()), 'automatic_replay_allowed': False}
        try:
            with self.db.transaction():
                self._event('finished', result)
                if uncertain:
                    self.db.execute(f'UPDATE {self.core}posts SET status=\'uncertain\',error=?,updated_at=? '
                        'WHERE id=? AND buffer_id=? AND status=\'queued\'',
                        ('Remote management outcome unknown; reconcile before any resend', iso(self.clock()),
                         payload['post_id'], payload['remote_id']))
        except Exception:
            # The started marker still prevents another mutation after receipt failure.
            pass
        raise RemoteOperationError(code, uncertain=uncertain, receipt=result)

    def execute(self, kind, payload):
        payload_hash = self._payload(kind, payload)
        self._guard(kind, payload, lease=False)
        if prior := self._previous(payload_hash):
            return prior
        self._guard(kind, payload)
        if self.api is None or self.api.channel != payload['channel_id']:
            raise RemoteOperationError('remote_target_mismatch')
        with self.db.lock() as acquired:
            if not acquired:
                raise RemoteOperationError('remote_management_busy')
            local = self._local(payload)
            snapshot = self.api.snapshot(self.clock(), self.clock() - timedelta(days=7))
            self._channel(snapshot, payload)
            if not any(post.get('id') == payload['remote_id'] for post in snapshot['queue']):
                raise RemoteOperationError('remote_post_not_scheduled')
            before = self._read(payload['remote_id'])
            if before is None or before.get('channelId') != payload['channel_id']:
                raise RemoteOperationError('remote_target_mismatch')
            if remote_fingerprint(before) != payload['expected_remote_fingerprint']:
                raise RemoteOperationError('remote_version_conflict')
            due = parse_date(before['dueAt'])
            if (before['status'] != 'scheduled' or before.get('sentAt') is not None
                    or due is None or due < self.clock() + timedelta(seconds=120)):
                raise RemoteOperationError('remote_post_not_scheduled')
            actions = set(before['allowedActions'])
            if kind == 'cancel_remote' and 'deletePost' not in actions or kind == 'edit_remote' and 'updatePostSchedule' not in actions:
                raise RemoteOperationError('remote_permission_unavailable')
            variables = {'input': {'id': payload['remote_id']}}
            if kind == 'edit_remote':
                self._edit_content_guard(local, before)
                new_due = parse_date(payload['patch']['due_at'])
                if (new_due < self.clock() + timedelta(seconds=120) or new_due > self.clock() + timedelta(days=30)
                        or parse_date(local['expires_at']) is None or new_due >= parse_date(local['expires_at'])):
                    raise RemoteOperationError('remote_schedule_invalid')
                variables['input'].update(dueAt=iso(new_due), mode='customScheduled')
            self._guard(kind, payload)
            with self.db.transaction():
                self._guard(kind, payload)
                if kind == 'edit_remote':
                    current_local = self._local(payload)
                    if current_local['updated_at'] != local['updated_at']:
                        raise RemoteOperationError('local_remote_mapping_changed')
                    self._edit_content_guard(current_local, before)
                if self._event('started', {'version': 1, 'task_id': self.task['id'], 'kind': kind,
                        'post_id': payload['post_id'], 'remote_id': payload['remote_id'],
                        'payload_hash': payload_hash, 'before_fingerprint': remote_fingerprint(before)}) != 1:
                    raise RemoteOperationError('external_result_unknown', uncertain=True)
            previous_context = self.api.central_submission_context
            try:
                self._guard(kind, payload)
                if kind == 'edit_remote':
                    self._edit_content_guard(self._local(payload), before)
                self.api.central_submission_context = {'task_id': self.task['id'], 'lease_token': self.task['lease_token']}
                raw = self.api.query(EDIT if kind == 'edit_remote' else DELETE, variables, self.clock(), mutation=True)
            except (DefinitiveRejection, BudgetExceeded):
                self._failure('provider_rejected', payload, before, uncertain=False)
            except Exception:
                self._failure('external_result_unknown', payload, before, uncertain=True)
            finally:
                self.api.central_submission_context = previous_context
            if not isinstance(raw, dict) or raw.get('errors'):
                self._failure('external_result_unknown', payload, before, uncertain=True)
            result = raw.get('editPost' if kind == 'edit_remote' else 'deletePost')
            if not isinstance(result, dict):
                self._failure('external_result_unknown', payload, before, uncertain=True)
            if result.get('__typename') in KNOWN_REJECTIONS:
                self._failure('provider_rejected', payload, before, uncertain=False)
            expected_type = 'PostActionSuccess' if kind == 'edit_remote' else 'DeletePostSuccess'
            if result.get('__typename') != expected_type:
                self._failure('external_result_unknown', payload, before, uncertain=True)
            try:
                if kind == 'edit_remote':
                    acknowledged = result.get('post')
                    after = self._read(payload['remote_id'])
                    if after is None or remote_fingerprint(acknowledged) != remote_fingerprint(after):
                        raise RemoteOperationError('remote_readback_unconfirmed')
                    unchanged = canonical_remote(before)
                    observed = canonical_remote(after)
                    # Only the intended schedule fields/version may change.
                    for key in ('id', 'channel_id', 'text', 'created_at', 'sent_at', 'external_link',
                                'scheduling_type', 'assets', 'metadata'):
                        if observed[key] != unchanged[key]:
                            raise RemoteOperationError('remote_readback_conflict')
                    if (observed['status'] != 'scheduled' or observed['share_mode'] != 'customScheduled'
                            or parse_date(observed['due_at']) != new_due):
                        raise RemoteOperationError('remote_readback_conflict')
                    receipt = {'before': remote_summary(before), 'after': remote_summary(after),
                               'remote_status': 'scheduled', 'due_at': iso(new_due)}
                else:
                    if result.get('id') != payload['remote_id']:
                        raise RemoteOperationError('remote_readback_conflict')
                    direct = 'not_visible'
                    try:
                        after = self.api.get_post(payload['remote_id'], self.clock())
                    except RemoteError:
                        # Existing Buffer.get_post does not expose GraphQL's NOT_FOUND
                        # code. Do not mislabel a generic read error as proven absence.
                        direct, after = 'unavailable', None
                    if after is not None:
                        raise RemoteOperationError('remote_readback_conflict')
                    checked = self.api.snapshot(self.clock(), self.clock() - timedelta(days=7))
                    self._channel(checked, payload)
                    if any(post.get('id') == payload['remote_id'] for post in checked['posts'] + checked['queue']):
                        raise RemoteOperationError('remote_readback_conflict')
                    receipt = {'before': remote_summary(before), 'remote_status': 'deleted_from_buffer',
                               'direct_readback': direct, 'complete_queue_verified_absent': True,
                               'delete_acknowledged': True, 'platform_post_deleted': False}
                receipt.update(version=1, task_id=self.task['id'], post_id=payload['post_id'],
                    remote_id=payload['remote_id'], kind=kind, status='confirmed',
                    observed_at=iso(self.clock()), automatic_replay_allowed=False,
                    remote_compare=COMPARE_LIMITATION)
            except Exception:
                self._failure('external_result_unknown', payload, before, uncertain=True)
            try:
                with self.db.transaction():
                    self._guard(kind, payload)
                    changed = self.db.execute(f'UPDATE {self.core}posts SET status=?,due_at=?,error=NULL,updated_at=? '
                        'WHERE id=? AND buffer_id=? AND status=\'queued\' AND updated_at=?',
                        ('queued' if kind == 'edit_remote' else 'cancelled',
                         iso(new_due) if kind == 'edit_remote' else local['due_at'], iso(self.clock()),
                         local['id'], payload['remote_id'], local['updated_at'])).rowcount
                    if changed != 1:
                        raise RemoteOperationError('local_remote_mapping_changed')
                    if self._event('finished', receipt) != 1:
                        raise RemoteOperationError('remote_receipt_invalid')
            except Exception:
                self._failure('external_result_unknown', payload, before, uncertain=True)
            return receipt
