"""One explicit post, published through Buffer shareNow.

The operator names exactly one local inventory id, or the GitHub inbox id that
maps to exactly one accepted inventory row. A ready row is created with
``mode: shareNow``. A row already queued in Buffer is edited to ``shareNow``
and is never created a second time.

The random slot and the quiet window are not consulted. Pause, the publication
kill switch, ``AUTOPOST_ENABLED``, approval, expiry and a paused Buffer queue
still apply. Buffer's own daily limit is not bypassed.

Once Buffer accepts the post, its real ``dueAt`` or ``sentAt`` is stored.
Later inventory runs already count ``queued`` / ``published`` rows toward the
daily target and the minimum gap, so this post counts. It does not reserve an
extra future random slot.

createPost has no idempotency key. The ready row is claimed in the same
transaction as a started receipt. An unknown result stays ``uncertain`` and is
not retried. A repeated run of the same task returns the stored receipt.
"""

import json
import re
import uuid

from .ai import BudgetExceeded
from .buffer import AttachmentUnavailable, DefinitiveRejection, PlatformLengthRejected, QueueFull
from .central_control import Store, identity, request_hash
from .central_workflow import WorkflowError
from .publication import matches_publication, pin_publication, publication_for
from .transport import RemoteError
from .util import iso, parse_date


_ACTOR = re.compile(r'[A-Za-z0-9@._:+-]{1,128}')


def _encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _event_id(task_id, name):
    return str(uuid.uuid5(uuid.UUID(task_id), 'publish-now:' + name))


def _notice(delay):
    gap = ('此条计入当日目标，并把 Buffer 返回的实际时间当作之后自动排期的最小间隔起点。'
           '它不占用另一个随机时段。')
    if delay:
        return (f'Buffer 已接受立即发布（shareNow），返回的实际时间比请求晚 {delay} 秒。'
                f'这不是随机排期。{gap}')
    return f'Buffer 已按 shareNow 立即接受，没有额外等待。{gap}'


class Publisher:
    def __init__(self, pipeline, task, clock):
        self.pipeline, self.task, self.clock = pipeline, task, clock
        self.db = pipeline.db
        self.api = pipeline.publisher
        self.control = Store(self.db)
        self.core = 'xautoposter.' if self.db.pg else ''

    def execute(self):
        now = self.clock()
        payload = self._payload()
        self._proof(payload, now)
        if self.db.paused()['paused']:
            raise WorkflowError('module_paused')
        if prior := self._previous():
            return prior
        with self.db.lock() as acquired:
            if not acquired:
                raise WorkflowError('module_paused')
            self._proof(payload, self.clock())
            if self.db.paused()['paused']:
                raise WorkflowError('module_paused')
            if prior := self._previous():
                return prior
            local = self._post(payload['post_id'])
            if local['status'] != 'published':
                # Channel read also refreshes the account id checked by postbox approval.
                self._open_channel(self.clock())
            self._eligible(local, self.clock())
            recorded = self._recorded(local, self.clock())
            if recorded is not None:
                return recorded
            if local['status'] == 'ready':
                return self._create(local, payload, self.clock())
            if local['status'] == 'queued':
                return self._edit(local, payload, self.clock())
            raise WorkflowError('content_rejected')

    def _payload(self):
        payload = self.task.get('payload')
        if not isinstance(payload, dict) or set(payload) != {'post_id'}:
            raise WorkflowError('content_rejected')
        try:
            identity(payload['post_id'])
        except Exception:
            raise WorkflowError('content_rejected') from None
        return payload

    def _proof(self, payload, now):
        """The console writes audit kind enqueue_task; the Python store writes publish_now."""
        try:
            identity(self.task['id'])
            identity(self.task['lease_token'])
        except (KeyError, TypeError, ValueError):
            raise WorkflowError('content_rejected') from None
        rows = self.db.rows(
            'SELECT t.id,t.kind,t.status,t.actor,t.payload_json,t.cancel_requested,t.lease_token,'
            't.lease_expires_at,t.config_version,t.max_attempts,t.created_at,'
            'o.id AS operation_id,o.kind AS operation_kind,o.request_hash,o.response_json,'
            'o.created_at AS operation_at,a.actor AS audit_actor,a.kind AS audit_kind,a.created_at AS audit_at '
            f'FROM {self.control.table("tasks")} t '
            f'JOIN {self.control.table("audit")} a ON a.target_id=t.id '
            f'JOIN {self.control.table("operations")} o ON o.id=a.operation_id WHERE t.id=?',
            (self.task['id'],))
        if len(rows) != 1:
            raise WorkflowError('content_rejected')
        row = rows[0]
        owner = row['actor']
        expected = request_hash({'kind': 'publish_now', 'payload': payload,
                                 'config_version': row['config_version'], 'max_attempts': 1, 'actor': owner})
        try:
            response = json.loads(row['response_json'])
            stored_payload = json.loads(row['payload_json'])
        except (TypeError, ValueError):
            raise WorkflowError('content_rejected') from None
        if (row['kind'] != 'publish_now' or stored_payload != payload or row['max_attempts'] != 1
                or type(row['config_version']) is not int or row['config_version'] < 1
                or not isinstance(owner, str) or not _ACTOR.fullmatch(owner) or owner.startswith('system:')
                or row['audit_actor'] != owner or row['audit_kind'] not in ('publish_now', 'enqueue_task')
                or row['operation_kind'] != 'enqueue_task' or row['request_hash'] != expected
                or response != {'operation_id': row['operation_id'], 'kind': 'enqueue_task',
                                'accepted': True, 'task_id': self.task['id']}
                or row['created_at'] != row['operation_at'] or row['created_at'] != row['audit_at']
                or row['lease_token'] != self.task['lease_token']
                or row['status'] != 'running' or row['cancel_requested'] not in (False, 0)
                or parse_date(row['lease_expires_at']) is None or parse_date(row['lease_expires_at']) <= now):
            if row['status'] != 'running' or row['cancel_requested'] not in (False, 0) or row['lease_token'] != self.task['lease_token'] or parse_date(row['lease_expires_at']) is None or parse_date(row['lease_expires_at']) <= now:
                raise WorkflowError('lease_lost')
            raise WorkflowError('content_rejected')

    def _previous(self):
        started = self.db.one(f'SELECT message FROM {self.core}events WHERE id=?',
                              (_event_id(self.task['id'], 'started'),))
        finished = self.db.one(f'SELECT message FROM {self.core}events WHERE id=?',
                               (_event_id(self.task['id'], 'finished'),))
        if finished:
            try:
                result = json.loads(finished['message'])
            except (TypeError, ValueError):
                raise WorkflowError('external_result_unknown', uncertain=True) from None
            if result.get('status') == 'confirmed':
                return {key: result[key] for key in result if key != 'status'} | {'status': 'confirmed'}
            code = result.get('error_code') or 'external_result_unknown'
            raise WorkflowError(code if code in ('provider_rejected', 'budget_exceeded', 'content_rejected', 'module_paused') else 'external_result_unknown',
                                uncertain=result.get('outcome') == 'unknown')
        if started:
            raise WorkflowError('external_result_unknown', uncertain=True)
        return None

    def _insert_event(self, name, value):
        body = _encoded(value)
        if len(body.encode()) > 4000:
            raise WorkflowError('task_failed')
        return self.db.execute(
            f'INSERT INTO {self.core}events(id,created_at,severity,event_type,message) '
            'VALUES(?,?,?,?,?) ON CONFLICT DO NOTHING',
            (_event_id(self.task['id'], name), iso(self.clock()), 'info', 'publish_now_' + name, body)).rowcount

    def _open_channel(self, now):
        if self.api is None or not hasattr(self.api, 'channel_info') or not hasattr(self.api, 'share_now'):
            raise WorkflowError('credentials_missing')
        try:
            channel = self.api.channel_info(now)
        except DefinitiveRejection:
            raise WorkflowError('module_paused') from None
        except BudgetExceeded:
            raise WorkflowError('budget_exceeded') from None
        except RemoteError:
            raise WorkflowError('provider_rejected') from None
        if (not isinstance(channel, dict) or channel.get('id') != getattr(self.api, 'channel', None)
                or channel.get('isQueuePaused') is not False or channel.get('isDisconnected') is not False
                or channel.get('isLocked') is not False):
            raise WorkflowError('module_paused')

    def _post(self, post_id):
        local = self._row(post_id)
        if local:
            return local
        try:
            from .github_postbox import Store as PostboxStore
            table = PostboxStore(self.db).table('items')
            rows = self.db.rows(
                f'SELECT DISTINCT core_post_id FROM {table} WHERE post_id=? AND status=\'accepted\' '
                'AND core_post_id IS NOT NULL', (post_id,))
        except Exception:
            rows = []
        ids = [row['core_post_id'] for row in rows if row.get('core_post_id')]
        if len(set(ids)) != 1:
            raise WorkflowError('content_rejected')
        local = self._row(ids[0])
        if not local:
            raise WorkflowError('content_rejected')
        return local

    def _row(self, post_id):
        return self.db.one(
            'SELECT posts.*, topics.label AS topic_label FROM posts '
            'JOIN topics ON topics.id=posts.topic_id WHERE posts.id=?', (post_id,))

    def _eligible(self, local, now):
        if local['status'] in ('sending', 'uncertain'):
            raise WorkflowError('content_rejected')
        if local['status'] not in ('ready', 'queued', 'published'):
            raise WorkflowError('content_rejected')
        if local['status'] == 'published':
            return
        if parse_date(local.get('expires_at')) is None or parse_date(local['expires_at']) <= now:
            raise WorkflowError('content_rejected')
        try:
            reason = self.pipeline.post_policy_reason(local, now)
        except Exception:
            raise WorkflowError('content_rejected') from None
        if reason:
            raise WorkflowError('content_rejected')

    def _recorded(self, local, now):
        """A finished or already-due post is not sent again."""
        if local['status'] == 'published' and local.get('buffer_id'):
            return self._existing(local, 'already_published')
        if local['status'] == 'queued' and local.get('buffer_id'):
            due = parse_date(local.get('due_at'))
            if due is not None and due <= now:
                return self._existing(local, 'already_due')
        if local['status'] == 'ready' and local.get('buffer_id'):
            raise WorkflowError('content_rejected')
        if local['status'] == 'queued' and not local.get('buffer_id'):
            raise WorkflowError('content_rejected')
        return None

    def _existing(self, local, state):
        return {'status': 'confirmed', 'outcome': state, 'post_id': local['id'],
                'buffer_id': local['buffer_id'], 'local_status': local['status'],
                'due_at': local.get('due_at'), 'published_at': local.get('published_at'),
                'buffer_mutations': 0, 'share_mode': 'shareNow', 'delay_seconds': 0,
                'counts_toward_daily_target': True, 'counts_toward_minimum_gap': True,
                'bypasses_random_slot': True, 'bypasses_quiet_window': True,
                'notice': '这条已有发布或已到点的排队记录，没有再次调用 Buffer。它仍计入当日目标和最小间隔。'}

    def _create(self, local, payload, now):
        try:
            submission = pin_publication(local)
            publication_for(submission)
        except (TypeError, ValueError):
            raise WorkflowError('content_rejected') from None
        body = {'version': 1, 'task_id': self.task['id'], 'post_id': local['id'], 'action': 'create'}
        with self.db.transaction():
            self._proof(payload, self.clock())
            changed = self.db.execute(
                "UPDATE posts SET status='sending',due_at=?,submitted_at=?,updated_at=?,evidence_json=? "
                "WHERE id=? AND status='ready' AND buffer_id IS NULL",
                (iso(now), iso(now), iso(now), submission['evidence_json'], local['id'])).rowcount == 1
            if not changed or self._insert_event('started', body) != 1:
                raise WorkflowError('content_rejected')
        previous = getattr(self.api, 'central_submission_context', None)
        try:
            self._proof(payload, self.clock())
            if self.db.paused()['paused']:
                raise WorkflowError('module_paused')
            self.api.central_submission_context = {'task_id': self.task['id'], 'lease_token': self.task['lease_token']}
            remote = self.api.share_now(submission, self.clock())
        except WorkflowError:
            self._release_ready(local['id'], 'Immediate publish stopped before Buffer accepted it')
            raise
        except QueueFull:
            self._release_ready(local['id'], 'Queue full; immediate post was not accepted')
            self._finish_rejected(local, 'provider_rejected')
            raise WorkflowError('provider_rejected') from None
        except BudgetExceeded:
            self._release_ready(local['id'], 'Rate budget exhausted; immediate post was not accepted')
            self._finish_rejected(local, 'budget_exceeded')
            raise WorkflowError('budget_exceeded') from None
        except (DefinitiveRejection, AttachmentUnavailable, PlatformLengthRejected):
            self._release_ready(local['id'], 'Buffer rejected the immediate post before acceptance')
            self._finish_rejected(local, 'provider_rejected')
            raise WorkflowError('provider_rejected') from None
        except Exception:
            self._uncertain(local, payload)
            raise WorkflowError('external_result_unknown', uncertain=True) from None
        else:
            try:
                publication_for(submission)
                if not matches_publication(remote, publication_for(submission)):
                    raise WorkflowError('content_rejected')
            except WorkflowError:
                self._uncertain(local, payload)
                raise WorkflowError('external_result_unknown', uncertain=True) from None
            return self._confirm(local, remote, 'create')
        finally:
            self.api.central_submission_context = previous

    def _edit(self, local, payload, now):
        if not hasattr(self.api, 'share_queued') or not hasattr(self.api, 'get_post'):
            raise WorkflowError('capability_unavailable')
        body = {'version': 1, 'task_id': self.task['id'], 'post_id': local['id'],
                'action': 'edit', 'remote_id': local['buffer_id']}
        try:
            current = self.api.get_post(local['buffer_id'], now)
        except RemoteError:
            raise WorkflowError('provider_rejected') from None
        except BudgetExceeded:
            raise WorkflowError('budget_exceeded') from None
        self._remote_matches(local, current)
        if current.get('status') == 'sent' and parse_date(current.get('sentAt')):
            self.pipeline.apply_remote(local, current, now)
            saved = self._row(local['id'])
            return self._existing(saved, 'already_published')
        due = parse_date(current.get('dueAt'))
        if current.get('status') != 'scheduled' or due is None or due <= now:
            raise WorkflowError('content_rejected')
        with self.db.transaction():
            self._proof(payload, self.clock())
            fresh = self._row(local['id'])
            if not fresh or fresh['status'] != 'queued' or fresh['buffer_id'] != local['buffer_id'] or fresh['updated_at'] != local['updated_at']:
                raise WorkflowError('content_rejected')
            if self._insert_event('started', body) != 1:
                raise WorkflowError('content_rejected')
        previous = getattr(self.api, 'central_submission_context', None)
        try:
            self._proof(payload, self.clock())
            if self.db.paused()['paused']:
                raise WorkflowError('module_paused')
            self.api.central_submission_context = {'task_id': self.task['id'], 'lease_token': self.task['lease_token']}
            remote = self.api.share_queued(local['buffer_id'], self.clock())
        except WorkflowError:
            raise
        except (QueueFull, DefinitiveRejection):
            self._finish_rejected(local, 'provider_rejected')
            raise WorkflowError('provider_rejected') from None
        except BudgetExceeded:
            self._finish_rejected(local, 'budget_exceeded')
            raise WorkflowError('budget_exceeded') from None
        except Exception:
            self._uncertain(local, payload)
            raise WorkflowError('external_result_unknown', uncertain=True) from None
        else:
            try:
                self._remote_matches(local, remote)
            except WorkflowError:
                self._uncertain(local, payload)
                raise WorkflowError('external_result_unknown', uncertain=True) from None
            return self._confirm(local, remote, 'edit')
        finally:
            self.api.central_submission_context = previous

    def _remote_matches(self, local, remote):
        try:
            expected = publication_for(local, legacy_if_unpinned=True)
        except (TypeError, ValueError):
            raise WorkflowError('content_rejected') from None
        if (not isinstance(remote, dict) or remote.get('id') != local['buffer_id']
                or remote.get('channelId') != getattr(self.api, 'channel', None)
                or not matches_publication(remote, expected)):
            raise WorkflowError('content_rejected')

    def _confirm(self, local, remote, action):
        now = self.clock()
        delay = remote.get('_immediate_delay_seconds')
        if type(delay) is not int or delay < 0:
            self._uncertain(local, {'post_id': local['id']})
            raise WorkflowError('external_result_unknown', uncertain=True)
        try:
            with self.db.transaction():
                self.pipeline.apply_remote({**local, 'due_at': iso(now)}, remote, now)
                saved = self._row(local['id'])
                if not saved or saved['status'] not in ('queued', 'published') or saved['buffer_id'] != remote.get('id'):
                    raise WorkflowError('external_result_unknown', uncertain=True)
                receipt = {'version': 1, 'task_id': self.task['id'], 'status': 'confirmed', 'action': action,
                           'outcome': 'share_now', 'post_id': saved['id'], 'buffer_id': saved['buffer_id'],
                           'local_status': saved['status'], 'due_at': saved.get('due_at'),
                           'published_at': saved.get('published_at'), 'buffer_mutations': 1,
                           'share_mode': 'shareNow', 'delay_seconds': delay,
                           'counts_toward_daily_target': True, 'counts_toward_minimum_gap': True,
                           'bypasses_random_slot': True, 'bypasses_quiet_window': True,
                           'notice': _notice(delay)}
                if self._insert_event('finished', receipt) != 1:
                    raise WorkflowError('external_result_unknown', uncertain=True)
                self.db.event('publish_now', _encoded({'post_id': saved['id'], 'buffer_id': saved['buffer_id'],
                    'delay_seconds': delay, 'local_status': saved['status']}), now, 'info')
        except WorkflowError:
            self._uncertain(local, {'post_id': local['id']})
            raise
        return receipt

    def _release_ready(self, post_id, error):
        self.db.execute(
            "UPDATE posts SET status='ready',due_at=NULL,submitted_at=NULL,error=?,updated_at=? "
            "WHERE id=? AND status='sending' AND buffer_id IS NULL",
            (error, iso(self.clock()), post_id))

    def _finish_rejected(self, local, code):
        try:
            self._insert_event('finished', {'version': 1, 'task_id': self.task['id'], 'post_id': local['id'],
                                            'status': 'rejected', 'outcome': 'rejected', 'error_code': code,
                                            'buffer_mutations': 0})
        except Exception:
            pass

    def _uncertain(self, local, payload):
        try:
            with self.db.transaction():
                self.db.execute(
                    "UPDATE posts SET status='uncertain',error=?,updated_at=? WHERE id=? AND status IN ('sending','queued')",
                    ('Immediate publish outcome unknown; reconcile before any resend', iso(self.clock()), local['id']))
                self._insert_event('finished', {'version': 1, 'task_id': self.task['id'], 'post_id': local['id'],
                                                'status': 'unknown', 'outcome': 'unknown',
                                                'error_code': 'external_result_unknown', 'buffer_mutations': 0})
        except Exception:
            pass


def publish_now(pipeline, task, clock):
    return Publisher(pipeline, task, clock).execute()
