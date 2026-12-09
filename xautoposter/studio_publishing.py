"""One confirmed studio request through the sole central publisher.

The request, exact delivery mode and owner are immutable. A deterministic task
and inventory identity prevent retries from turning an unknown send into a
second post. The final Buffer boundary rechecks the actual HTTP input.
"""
import json
import uuid

from .central_control import Store, identity, request_hash
from .central_workflow import WorkflowError
from .content_workbench import WorkbenchError, encoded, sha
from .manual_publication import allowed, bridge, delivery_mode, refresh_receipts, table
from .publication import publication_for
from .publish_now import Publisher
from .util import iso, parse_date


def owner_actor(owner):
    if not isinstance(owner, str) or not owner:
        raise WorkflowError('content_rejected')
    return 'studio:' + sha(owner)


def inventory_id(publication_id):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, 'studio-manual:' + identity(publication_id)))


def transport_event_id(task_id):
    return str(uuid.uuid5(uuid.UUID(task_id), 'studio-http-started'))


def mark_transport_start(db, context, now):
    core = 'xautoposter.' if db.pg else ''
    inserted = db.execute(f'INSERT INTO {core}events(id,created_at,severity,event_type,message) '
        "VALUES(?,?,'info','studio_http_started',?) ON CONFLICT DO NOTHING",
        (transport_event_id(context['task_id']), iso(now), encoded({'task_id': context['task_id']}))).rowcount
    if inserted != 1:
        from .central_runtime import CentralSubmissionBlocked
        raise CentralSubmissionBlocked('studio_transport_already_started')


def can_defer(db, task, now):
    """Only a still-ready random request that never reached HTTP may wait again."""
    request, payload, binding = task_proof(db, task, now)
    core = 'xautoposter.' if db.pg else ''
    post = db.one(f'SELECT * FROM {core}posts WHERE id=?', (inventory_id(request['id']),))
    return bool(payload['delivery_mode'] == 'random_queue' and post and post['status'] == 'ready'
                and not post['buffer_id'] and parse_date(post['expires_at']) > now
                and json.loads(post['evidence_json']).get('studio_publication') == binding
                and not db.one(f'SELECT id FROM {core}events WHERE id=?', (transport_event_id(task['id']),)))


def task_receipt(db, task, status, result, error_code, now):
    """Called in the task-completion transaction so errors cannot look pending."""
    payload = json.loads(task['payload_json'])
    row = db.one(f'SELECT * FROM {table(db)} WHERE id=?', (payload['publication_id'],))
    if not row or row['status'] not in ('requested', 'ready'):
        return
    current = json.loads(row['result_json'])
    mode = delivery_mode(json.loads(row['payload_json']))
    state = row['status']
    display = result.get('status', current.get('status', state))
    if status in ('failed', 'uncertain', 'cancelled'):
        display = 'uncertain' if status == 'uncertain' else 'rejected'
        if state == 'requested':
            state = 'unknown' if status == 'uncertain' else 'rejected'
        elif status != 'uncertain':
            # A configuration/expiry/local failure may be corrected in a new
            # draft revision only when there is durable proof that no HTTP write
            # started. Keep the cancelled inventory and request as history.
            core = 'xautoposter.' if db.pg else ''
            studio = 'xstudio.' if db.pg else ''
            post = db.one(f'SELECT * FROM {core}posts WHERE id=?', (inventory_id(row['id']),))
            if (post and post['status'] in ('ready', 'expired') and not post['buffer_id']
                    and json.loads(post['evidence_json']).get('studio_publication', {}).get('task_id') == task['id']
                    and not db.one(f'SELECT id FROM {core}events WHERE id=?', (transport_event_id(task['id']),))):
                db.execute(f"UPDATE {core}posts SET status='cancelled',error=?,updated_at=? WHERE id=?",
                           ('Studio request stopped before HTTP; confirm a new revision', iso(now), post['id']))
                db.execute(f"UPDATE {studio}studio_drafts SET status='editing',approval_post_id=NULL,reviewed_at=NULL,updated_at=? "
                           "WHERE id=? AND status='approved' AND current_revision=? AND approval_post_id=?",
                           (iso(now), row['draft_id'], row['revision'], post['id']))
                state = 'rejected'
    receipt = {**current, 'status': display, 'delivery_mode': mode, 'task_id': task['id'],
               'task_status': status, 'error_code': error_code, 'observed_at': iso(now),
               'requires_new_confirmation': status in ('failed', 'cancelled') and state == 'rejected',
               'requires_reconciliation': status == 'uncertain' or status in ('failed', 'cancelled') and state == 'ready'}
    if result.get('retry_after_seconds'):
        receipt['retry_after_seconds'] = result['retry_after_seconds']
        receipt['reason'] = result.get('execution_status', 'no_publication_slot')
    db.execute(f'UPDATE {table(db)} SET status=?,result_json=?,updated_at=? WHERE id=?',
               (state, encoded(receipt), iso(now), row['id']))


def checked_request(control, publication_id, version, now):
    """Validate the original public confirmation, including its mode and owner."""
    identity(publication_id)
    state = control.config_state()
    if state['status'] != 'applied' or state['applied_version'] != version:
        raise WorkflowError('configuration_not_applied')
    cutoff = parse_date(control.config_version(version)['created_at'])
    row = control.db.one(f'SELECT * FROM {table(control.db)} WHERE id=?', (publication_id,))
    if not row or row['status'] not in ('requested', 'ready'):
        raise WorkflowError('content_rejected')
    try:
        payload = json.loads(row['payload_json'])
        created, until = parse_date(row['created_at']), parse_date(row['expires_at'])
        fields = {'version', 'draft_id', 'revision', 'brief_id', 'content_hash', 'text', 'claims',
                  'selection', 'source_digest', 'policy_hash', 'target', 'confirm_until',
                  'review_mode', 'delivery_mode'}
        if (not isinstance(payload, dict) or set(payload) != fields or type(payload['version']) is not int
                or payload['version'] != 2 or delivery_mode(payload) not in ('random_queue', 'publish_now')
                or not created or not cutoff or not cutoff < created <= now
                or not until or not created <= until or (until - created).total_seconds() > 600
                or payload['confirm_until'] != row['expires_at'] or payload['review_mode'] != 'owner_manual'
                or type(row['revision']) is not int or payload['revision'] != row['revision']
                or payload['draft_id'] != row['draft_id'] or sha(encoded(payload)) != row['preview_hash']):
            raise ValueError
        confirm = {'operation_id': row['id'], 'draft_id': row['draft_id'],
                   'expected_revision': row['revision'], 'preview_hash': row['preview_hash'],
                   'confirm_until': payload['confirm_until'], 'text': payload['text'],
                   'account_id': payload['target']['account_id'], 'delivery_mode': payload['delivery_mode']}
        if request_hash(confirm) != row['request_hash']:
            raise ValueError
        owner_actor(row['owner_sub'])
    except (KeyError, TypeError, ValueError, WorkbenchError):
        raise WorkflowError('content_rejected') from None
    return row, payload


def task_proof(db, task, now):
    """The immutable confirmation is the authority; the planner is only a courier."""
    control = Store(db)
    payload = task.get('payload')
    if not isinstance(payload, dict) or set(payload) != {'publication_id'}:
        raise WorkflowError('content_rejected')
    identity(task['id'])
    rows = db.rows(
        f'SELECT t.*,o.id AS operation_id,o.kind AS operation_kind,o.request_hash,'
        'o.response_json,o.created_at AS operation_at,a.actor AS audit_actor,a.kind AS audit_kind,'
        f'a.created_at AS audit_at FROM {control.table("tasks")} t '
        f'JOIN {control.table("audit")} a ON a.target_id=t.id '
        f'JOIN {control.table("operations")} o ON o.id=a.operation_id WHERE t.id=?', (task['id'],))
    if len(rows) != 1:
        raise WorkflowError('content_rejected')
    durable = rows[0]
    if (durable['status'] != 'running' or durable['lease_token'] != task.get('lease_token')
            or durable['cancel_requested'] or not parse_date(durable['lease_expires_at'])
            or parse_date(durable['lease_expires_at']) <= now):
        raise WorkflowError('lease_lost')
    request, approved = checked_request(control, payload['publication_id'], durable['config_version'], now)
    actor = owner_actor(request['owner_sub'])
    expected_hash = request_hash({'kind': 'publish_studio', 'payload': payload,
                                 'config_version': durable['config_version'], 'max_attempts': 1, 'actor': actor})
    try:
        if (durable['kind'] != 'publish_studio' or json.loads(durable['payload_json']) != payload
                or durable['max_attempts'] != 1 or durable['actor'] != actor
                or durable['audit_actor'] != actor or durable['audit_kind'] != 'publish_studio'
                or durable['operation_kind'] != 'enqueue_task' or durable['request_hash'] != expected_hash
                or durable['created_at'] != durable['operation_at'] or durable['created_at'] != durable['audit_at']
                or parse_date(durable['created_at']) < parse_date(request['created_at'])
                or json.loads(durable['response_json']) != {'operation_id': durable['operation_id'],
                    'kind': 'enqueue_task', 'accepted': True, 'task_id': durable['id']}):
            raise ValueError
    except (ValueError, TypeError):
        raise WorkflowError('content_rejected') from None
    return request, approved, {'publication_id': request['id'], 'task_id': durable['id'],
        'preview_hash': request['preview_hash'], 'delivery_mode': approved['delivery_mode'],
        'config_version': durable['config_version']}


def enqueue_confirmed(control, now, version):
    """Queue only fresh V2 confirmations; never revive old requests or failed tasks."""
    if not allowed():
        return 0
    cutoff = control.config_version(version)['created_at']
    stale = control.db.rows(f'SELECT id,payload_json FROM {table(control.db)} '
                            "WHERE status='requested' AND created_at<=? ORDER BY created_at,id LIMIT 50", (cutoff,))
    for row in stale:
        try:
            payload = json.loads(row['payload_json'])
            if payload.get('version') != 2:
                continue
            mode = delivery_mode(payload)
        except (ValueError, TypeError, AttributeError, WorkbenchError):
            continue
        control.db.execute(f"UPDATE {table(control.db)} SET status='rejected',result_json=?,updated_at=? "
                           "WHERE id=? AND status='requested'",
            (encoded({'status': 'rejected', 'delivery_mode': mode, 'requires_new_confirmation': True,
                      'error_code': 'configuration_not_applied', 'reason': 'configuration_changed_before_processing'}),
             iso(now), row['id']))
    rows = control.db.rows(f'SELECT id,payload_json FROM {table(control.db)} '
                          "WHERE status='requested' AND created_at>? ORDER BY created_at,id LIMIT 50", (cutoff,))
    count = 0
    for row in rows:
        try:
            request, _ = checked_request(control, row['id'], version, now)
        except (WorkflowError, ValueError, KeyError, TypeError):
            continue
        op = str(uuid.uuid5(uuid.NAMESPACE_URL, 'studio-publish-task:' + request['id']))
        if control.db.one(f'SELECT id FROM {control.table("operations")} WHERE id=?', (op,)):
            continue
        control.enqueue_task(kind='publish_studio', payload={'publication_id': request['id']},
                             config_version=version, operation_id=op, actor=owner_actor(request['owner_sub']),
                             now=now, max_attempts=1)
        count += 1
    return count


def require_http_intent(db, task, now, mutation_input):
    request, payload, binding = task_proof(db, task, now)
    core = 'xautoposter.' if db.pg else ''
    studio = 'xstudio.' if db.pg else ''
    post = db.one(f'SELECT * FROM {core}posts WHERE id=?', (inventory_id(request['id']),))
    draft = db.one(f'SELECT * FROM {studio}studio_drafts WHERE id=?', (request['draft_id'],))
    try:
        evidence = json.loads(post['evidence_json'])
        marker = evidence['manual_review']
        if (request['status'] != 'ready' or json.loads(request['result_json'])['post_id'] != post['id']
                or evidence.get('studio_publication') != binding or post['text'] != payload['text']
                or post['review_mode'] != 'owner_manual' or post['quality_score'] is not None or post['value_score'] is not None
                or marker != {'request_id': request['id'], 'preview_hash': request['preview_hash'],
                    'revision': request['revision'], 'owner_sub': request['owner_sub'],
                    'target': payload['target'], 'review_mode': 'owner_manual'}
                or draft['status'] != 'approved' or draft['current_revision'] != request['revision']
                or draft['approval_post_id'] != post['id'] or draft['brief_id'] != payload['brief_id']
                or parse_date(post['expires_at']) <= now or post['status'] not in ('ready', 'sending', 'queued')):
            raise ValueError
        if mutation_input is None:
            return
        if post['status'] not in ('sending', 'queued') or not isinstance(mutation_input, dict):
            raise ValueError
        immediate = payload['delivery_mode'] == 'publish_now'
        if 'id' in mutation_input:
            if (not immediate or post['status'] != 'queued' or not post['buffer_id']
                    or mutation_input != {'id': post['buffer_id'], 'mode': 'shareNow', 'schedulingType': 'automatic'}):
                raise ValueError
            return
        presented = publication_for(post)
        expected = {'channelId': payload['target']['channel_id'], 'text': presented['text'],
                    'assets': [], 'needsApproval': False, 'saveToDraft': False, 'aiAssisted': True,
                    'schedulingType': 'automatic', 'mode': 'shareNow' if immediate else 'customScheduled'}
        if not immediate:
            expected['dueAt'] = post['due_at']
            if not parse_date(post['due_at']) or parse_date(post['due_at']) <= now:
                raise ValueError
        if presented['quote_id']:
            expected['metadata'] = {'twitter': {'retweet': {'id': presented['quote_id'], 'comment': presented['text']}}}
        if mutation_input != expected or post['buffer_id']:
            raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError):
        raise WorkflowError('content_rejected') from None


class StudioImmediate(Publisher):
    """Reuse shareNow's durable claim, unknown handling and receipt lifecycle."""
    def _payload(self):
        request, _, _ = task_proof(self.db, self.task, self.clock())
        return {'post_id': inventory_id(request['id'])}

    def _proof(self, payload, now):
        request, approved, _ = task_proof(self.db, self.task, now)
        if payload != {'post_id': inventory_id(request['id'])} or approved['delivery_mode'] != 'publish_now':
            raise WorkflowError('content_rejected')


def execute(pipeline, task, clock, *, environ=None):
    if not allowed(environ) or pipeline.publisher is None:
        raise WorkflowError('capability_unavailable')
    db, api = pipeline.db, pipeline.publisher
    request, approved, binding = task_proof(db, task, clock())
    if db.paused()['paused']:
        raise WorkflowError('module_paused')
    with db.lock() as acquired:
        if not acquired:
            raise WorkflowError('module_paused')
        request, approved, binding = task_proof(db, task, clock())
        # Pin the live account before accepting the request into inventory.
        channel = api.channel_info(clock())
        if (channel.get('id') != api.channel or channel.get('isQueuePaused') is not False
                or channel.get('isDisconnected') is not False or channel.get('isLocked') is not False
                or approved['target'] != {'account_id': api._x_account_id, 'channel_id': api.channel}):
            raise WorkflowError('content_rejected')
        if request['status'] == 'requested':
            accepted = bridge(pipeline, clock(), task['id'], publication_slots=(clock(),), environ=environ,
                              publication_id=request['id'], central_binding=binding)
            if accepted['status'] != 'ready':
                raise WorkflowError('content_rejected')
        post = db.one('SELECT * FROM posts WHERE id=?', (inventory_id(request['id']),))
        if not post or json.loads(post['evidence_json']).get('studio_publication') != binding:
            raise WorkflowError('content_rejected')
        if post['status'] in ('sending', 'uncertain'):
            raise WorkflowError('external_result_unknown', uncertain=True)
        if post['status'] in ('queued', 'published'):
            refresh_receipts(pipeline, clock(), environ=environ)
            return {'publication_id': request['id'], 'post_id': post['id'], 'status': post['status'],
                    'delivery_mode': approved['delivery_mode'], 'buffer_mutations': 0}
        if post['status'] != 'ready':
            raise WorkflowError('content_rejected')
    previous_context = getattr(api, 'central_submission_context', None)
    previous_kind = getattr(api, 'central_mutation_kind', None)
    api.central_submission_context = {'task_id': task['id'], 'lease_token': task['lease_token']}
    api.central_mutation_kind = 'publish_studio'
    try:
        if approved['delivery_mode'] == 'publish_now':
            result = StudioImmediate(pipeline, task, clock).execute()
        else:
            run_id = str(uuid.uuid5(uuid.UUID(task['id']), 'studio-attempt:' + str(task.get('attempt', 1))))
            result = pipeline.run(clock(), run_id=run_id, inventory_only=True, post_ids=(post['id'],))
        refresh_receipts(pipeline, clock(), environ=environ)
        fresh = db.one('SELECT * FROM posts WHERE id=?', (post['id'],))
        if fresh['status'] in ('uncertain', 'sending'):
            raise WorkflowError('external_result_unknown', uncertain=True)
        if fresh['status'] == 'ready' and can_defer(db, task, clock()):
            return {'publication_id': request['id'], 'post_id': post['id'], 'status': 'deferred',
                    'delivery_mode': approved['delivery_mode'], 'submitted': 0, 'retry_after_seconds': 3600,
                    'execution_status': result['status']}
        if fresh['status'] not in ('queued', 'published'):
            raise WorkflowError('content_rejected')
        return {'publication_id': request['id'], 'post_id': post['id'], 'status': fresh['status'],
                'delivery_mode': approved['delivery_mode'], 'due_at': fresh['due_at'],
                'buffer_id': fresh['buffer_id'], 'published_at': fresh['published_at'],
                'execution_status': result['status'], 'submitted': result.get('submitted', result.get('buffer_mutations', 0))}
    except WorkflowError:
        raise
    except Exception:
        # A receipt/storage failure after transport began cannot justify another
        # create, even when the provider returned a successful response.
        if db.one('SELECT id FROM events WHERE id=?', (transport_event_id(task['id']),)):
            db.execute("UPDATE posts SET status='uncertain',updated_at=?,error=? "
                       "WHERE id=? AND status NOT IN ('queued','published')",
                       (iso(clock()), 'Studio HTTP result requires reconciliation', post['id']))
            refresh_receipts(pipeline, clock(), environ=environ)
            raise WorkflowError('external_result_unknown', uncertain=True) from None
        raise
    finally:
        api.central_submission_context = previous_context
        if previous_kind is None:
            del api.central_mutation_kind
        else:
            api.central_mutation_kind = previous_kind
