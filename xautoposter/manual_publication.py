"""Owner-reviewed originals, not model approvals. No network or model client.

The existing publisher alone owns locking, queue limits, budget, schedule and
delivery reconciliation. This optional bridge creates ready inventory only.
"""
import json
import os
import uuid
from datetime import timedelta

from .chat_selection import is_chat_pack, validate_selection
from .content_workbench import Store, WorkbenchError, encoded, identity, sha, valid_content
from .delivery_receipts import read_receipt
from .project_supply import current_evidence_reason
from .quality import draft_check, source_evidence_sufficient
from .util import digest, iso, parse_date


def table(db):
    return ('xstudio.' if db.pg else '') + 'studio_publications'


def allowed(environ=None):
    return (os.environ if environ is None else environ).get('CONTENT_MANUAL_PUBLICATION_ENABLED') == 'true'


def delivery_mode(payload):
    """Version one remains the original scheduled route, never immediate."""
    if type(payload.get('version')) is not int or payload['version'] not in (1, 2):
        raise WorkbenchError('publication_integrity_failed')
    if payload['version'] == 1:
        if 'delivery_mode' in payload:
            raise WorkbenchError('publication_integrity_failed')
        return 'random_queue'
    if payload.get('delivery_mode') not in ('random_queue', 'publish_now'):
        raise WorkbenchError('publication_integrity_failed')
    return payload['delivery_mode']


def _request(pipeline, row, now):
    try:
        return _checked_request(pipeline, row, now)
    except WorkbenchError:
        raise
    except (KeyError, TypeError, ValueError, AttributeError):
        raise WorkbenchError('publication_integrity_failed') from None


def _checked_request(pipeline, row, now):
    db, store = pipeline.db, Store(pipeline.db)
    identity(row['id'])
    identity(row['draft_id'])
    payload = json.loads(row['payload_json'])
    expected = {'version', 'draft_id', 'revision', 'brief_id', 'content_hash', 'text', 'claims',
                'selection', 'source_digest', 'policy_hash', 'target', 'confirm_until', 'review_mode'}
    delivery_mode(payload)
    if payload['version'] == 2:
        expected.add('delivery_mode')
    if (not isinstance(payload, dict) or set(payload) != expected
            or type(row['revision']) is not int or row['revision'] < 1
            or type(payload['revision']) is not int or payload['review_mode'] != 'owner_manual'
            or sha(encoded(payload)) != row['preview_hash'] or not row['owner_sub']
            or payload['draft_id'] != row['draft_id'] or payload['revision'] != row['revision']
            or payload['confirm_until'] != row['expires_at']):
        raise WorkbenchError('publication_integrity_failed')
    until, created = parse_date(row['expires_at']), parse_date(row['created_at'])
    # The ten-minute deadline limits the owner's confirmation, not consumption
    # by the original hourly publisher. Freshness is checked again below.
    if (not until or not created or not created <= now or not created <= until
            or until - created > timedelta(minutes=10)):
        raise WorkbenchError('confirmation_expired')
    target = {'account_id': getattr(pipeline.publisher, '_x_account_id', None),
              'channel_id': getattr(pipeline.publisher, 'channel', None)}
    if not all(target.values()) or payload['target'] != target:
        raise WorkbenchError('publication_target_changed')
    draft = store.current(row['draft_id'])
    brief, raw = store.brief(draft['brief_id'], now)
    if (draft['status'] != 'editing' or draft['approval_post_id'] or draft['current_revision'] != row['revision']
            or draft['brief_id'] != payload['brief_id'] or draft['content_hash'] != payload['content_hash']
            or json.loads(draft['claims_json']) != payload['claims']
            or brief['source_digest'] != payload['source_digest'] or not is_chat_pack(raw)
            or brief['policy_hash'] != payload['policy_hash']
            or payload['policy_hash'] != pipeline.content_config_hash()):
        raise WorkbenchError('publication_revision_or_policy_changed')
    validate_selection(payload['selection'], raw['news'])
    # Selection must match the existing immutable save receipt, not an arbitrary
    # client-supplied category or title at publication time.
    ops = db.rows(f'SELECT response_json FROM {store.table("operations")} '
                  "WHERE draft_id=? AND kind IN ('create','revise') AND status='complete'", (draft['id'],))
    receipts = [json.loads(op['response_json']) for op in ops]
    if not any((r.get('draft', r).get('revision') == row['revision']
                and r.get('selection') == payload['selection']) for r in receipts):
        raise WorkbenchError('manual_selection_receipt_missing')
    selected = set(payload['selection']['news_ids'])
    news = [n for n in raw['news'] if n['id'] in selected]
    if not source_evidence_sufficient(news, pipeline.cfg):
        raise WorkbenchError('insufficient_source_evidence')
    if current_evidence_reason(news, pipeline.cfg, now):
        raise WorkbenchError('source_no_longer_current') from None
    if pipeline.agent_evidence_reason(news, now):
        raise WorkbenchError('agent_evidence_unavailable')
    valid_content(draft['body'], payload['claims'], draft['producer'])
    cluster = {'key': 'manual:' + digest('|'.join(sorted(selected))),
               'label': payload['selection']['title'], 'content_type': payload['selection']['content_type'],
               'news': news, 'news_ids': sorted(selected)}
    recent = db.recent_posts(now - timedelta(days=pipeline.cfg['retention']['dedup_days']))
    checked, reason = draft_check({'body': draft['body'], 'claims': payload['claims']}, cluster, pipeline.cfg, recent)
    if reason:
        raise WorkbenchError(reason)
    if checked['text'] != payload['text']:
        raise WorkbenchError('publication_preview_changed')
    return payload, cluster, brief


def bridge(pipeline, now, run_id, *, publication_slots=(), environ=None,
           publication_id=None, central_binding=None):
    result = {'status': 'disabled', 'ai_calls': 0, 'ready_created': 0, 'publications': 0}
    if not allowed(environ):
        return result
    db, store = pipeline.db, Store(pipeline.db)
    if db.paused()['paused']:
        return {**result, 'status': 'paused'}
    # Caller owns the original publisher session lock. Never add a second timer,
    # retry a provider write, resume a pause, or bypass its slot calculation.
    if not publication_slots:
        return {**result, 'status': 'no_publication_slot'}
    with db.transaction():
        if publication_id is not None:
            identity(publication_id)
        row = db.one(f"SELECT * FROM {table(db)} WHERE status='requested'"
                     + (' AND id=?' if publication_id else '') + ' ORDER BY created_at,id LIMIT 1'
                     + (' FOR UPDATE' if db.pg else ''), (publication_id,) if publication_id else ())
        if not row:
            return {**result, 'status': 'empty'}
        # V2 requests belong to the central per-request executor. An older
        # inventory worker must never silently schedule a publish-now request.
        try:
            central_request = json.loads(row['payload_json'])
        except (ValueError, TypeError):
            central_request = None
        if isinstance(central_request, dict) and central_request.get('version') == 2 and not central_binding:
            return {**result, 'status': 'central_publication_required'}
        # The cloud editor uses its own lock. Lock the draft row as well so an
        # edit cannot race the final version check and queue insertion.
        db.one(f'SELECT id FROM {store.table("drafts")} WHERE id=?' + (' FOR UPDATE' if db.pg else ''),
               (row['draft_id'],))
        try:
            payload, cluster, brief = _request(pipeline, row, now)
            if parse_date(brief['expires_at']) <= min(publication_slots):
                raise WorkbenchError('source_expires_before_slot')
        except WorkbenchError as error:
            state = 'expired' if error.code in ('confirmation_expired', 'brief_expired') else 'rejected'
            db.execute(f'UPDATE {table(db)} SET status=?,result_json=?,updated_at=? WHERE id=? AND status=\'requested\'',
                       (state, encoded({'status': state, 'reason': error.code}), iso(now), row['id']))
            return {**result, 'status': state, 'reason': error.code}
        post_id = str(uuid.uuid5(uuid.NAMESPACE_URL, 'studio-manual:' + row['id']))
        evidence = {'news': cluster['news'], 'claims': payload['claims'], 'policy_hash': pipeline.policy_hash(),
                    'content_config_hash': payload['policy_hash'],
                    'content_type': cluster['content_type'], 'manual_review': {
                        'request_id': row['id'], 'preview_hash': row['preview_hash'], 'revision': row['revision'],
                        'owner_sub': row['owner_sub'], 'target': payload['target'], 'review_mode': 'owner_manual'}}
        if central_binding:
            evidence['studio_publication'] = central_binding
        db.execute('INSERT INTO topics(id,label,created_at) VALUES(?,?,?) ON CONFLICT DO NOTHING',
                   (cluster['key'], cluster['label'], iso(now)))
        inserted = db.execute('INSERT INTO posts(id,topic_id,text,text_hash,evidence_json,quality_score,value_score,review_mode,'
            'generated_at,expires_at,status,run_id,updated_at) VALUES(?,?,?,?,?,NULL,NULL,\'owner_manual\',?,?,\'ready\',?,?) '
            'ON CONFLICT DO NOTHING', (post_id, cluster['key'], payload['text'], digest(payload['text']),
            encoded(evidence), iso(now), brief['expires_at'], run_id, iso(now))).rowcount
        if inserted != 1:
            db.execute(f'UPDATE {table(db)} SET status=\'rejected\',result_json=?,updated_at=? WHERE id=?',
                       (encoded({'status': 'rejected', 'reason': 'duplicate_post'}), iso(now), row['id']))
            return {**result, 'status': 'rejected', 'reason': 'duplicate_post'}
        approved = db.execute(f'UPDATE {store.table("drafts")} SET status=\'approved\',approval_post_id=?,reviewed_at=?,updated_at=? '
                   'WHERE id=? AND current_revision=? AND status=\'editing\'',
                   (post_id, iso(now), iso(now), row['draft_id'], row['revision']))
        if approved.rowcount != 1:
            # Raising outside the rejection handler rolls back the inserted
            # post too; a lost compare-and-swap must never leave ready inventory.
            raise WorkbenchError('publication_revision_or_policy_changed')
        db.execute(f'UPDATE {table(db)} SET status=\'ready\',result_json=?,updated_at=? WHERE id=?',
                   (encoded({'status': 'ready', 'post_id': post_id, 'model_scores': None}), iso(now), row['id']))
        for news_id in cluster['news_ids']:
            db.execute('UPDATE news SET used=1 WHERE id=?', (news_id,))
        return {**result, 'status': 'ready', 'ready_created': 1, 'request_id': row['id']}


def approval_reason(pipeline, post, *, historical=False):
    """Revalidate an immutable owner request on every original send preflight."""
    if not allowed():
        return 'Manual publication permission is disabled'
    try:
        evidence = json.loads(post['evidence_json'])
        marker = evidence['manual_review']
        row = pipeline.db.one(f'SELECT * FROM {table(pipeline.db)} WHERE id=?', (marker['request_id'],))
        payload = json.loads(row['payload_json'])
        result = json.loads(row['result_json'])
        target = {'account_id': getattr(pipeline.publisher, '_x_account_id', None),
                  'channel_id': getattr(pipeline.publisher, 'channel', None)}
        draft = Store(pipeline.db).current(row['draft_id'])
        brief, raw = Store(pipeline.db).brief(draft['brief_id'], parse_date(post['generated_at']))
        selected = set(payload['selection']['news_ids'])
        expected_news = [n for n in raw['news'] if n['id'] in selected]
        if (row['status'] != 'ready' or result['post_id'] != post['id'] or payload['text'] != post['text']
                or post['id'] != str(uuid.uuid5(uuid.NAMESPACE_URL, 'studio-manual:' + row['id']))
                or delivery_mode(payload) not in ('random_queue', 'publish_now') or payload['review_mode'] != 'owner_manual'
                or payload['draft_id'] != row['draft_id'] or payload['brief_id'] != draft['brief_id']
                or payload['revision'] != row['revision'] or payload['content_hash'] != draft['content_hash']
                or sha(encoded(payload)) != row['preview_hash'] or payload['claims'] != evidence['claims']
                or payload['policy_hash'] != brief['policy_hash']
                or (not historical and payload['policy_hash'] != pipeline.content_config_hash())
                or payload['policy_hash'] != evidence['content_config_hash']
                or (not historical and evidence['policy_hash'] != pipeline.policy_hash())
                or payload['target'] != target
                or payload['source_digest'] != brief['source_digest'] or not is_chat_pack(raw)
                or expected_news != evidence['news'] or payload['selection']['content_type'] != evidence['content_type']
                or json.loads(draft['claims_json']) != payload['claims']
                or marker != {'request_id': row['id'], 'preview_hash': row['preview_hash'], 'revision': row['revision'],
                              'owner_sub': row['owner_sub'], 'target': target, 'review_mode': 'owner_manual'}
                or draft['status'] != 'approved' or draft['current_revision'] != row['revision']
                or draft['approval_post_id'] != post['id'] or post.get('review_mode') != 'owner_manual'
                or post.get('quality_score') is not None or post.get('value_score') is not None):
            return 'Manual approval does not match immutable request'
    except (KeyError, TypeError, ValueError, WorkbenchError):
        return 'Manual approval receipt unavailable'
    return None


def refresh_receipts(pipeline, now, *, environ=None):
    """Copy reconciled queue facts into the narrow workbench receipt, no reads.

    The immutable owner approval keeps status=ready. Only the original publisher
    can supply delivery facts. Buffer's sent state alone is not an X identity.
    """
    result = {'status': 'disabled', 'checked': 0, 'updated': 0, 'invalid': 0, 'network_calls': 0}
    if not allowed(environ):
        return result
    db = pipeline.db
    rows = db.rows(f"SELECT * FROM {table(db)} WHERE status='ready' ORDER BY updated_at,id LIMIT 200")
    for row in rows:
        result['checked'] += 1
        try:
            recorded = json.loads(row['result_json'])
            post = db.one('SELECT * FROM posts WHERE id=?', (recorded['post_id'],))
            if not post or approval_reason(pipeline, post, historical=True):
                result['invalid'] += 1
                continue
            state = post['status']
            if state not in {'ready', 'sending', 'uncertain', 'queued', 'published', 'failed',
                             'rejected', 'expired', 'cancelled'}:
                result['invalid'] += 1
                continue
            receipt = None
            if state == 'published':
                receipt = read_receipt(post, getattr(pipeline.publisher, '_x_account_id', None), now=now)
                if receipt and receipt['channel_id'] != getattr(pipeline.publisher, 'channel', None):
                    receipt = None
            status = 'awaiting_delivery_receipt' if state == 'published' and receipt is None else state
            if state == 'ready' and recorded.get('task_status') in ('failed', 'cancelled'):
                status = 'rejected'
            elif state == 'ready' and recorded.get('status') == 'deferred':
                status = 'deferred'
            snapshot = {'status': status, 'post_id': post['id'], 'model_scores': None,
                        'delivery_mode': delivery_mode(json.loads(row['payload_json'])),
                        'queue_status': state, 'buffer_id': post.get('buffer_id'),
                        'account_id': getattr(pipeline.publisher, '_x_account_id', None),
                        'channel_id': getattr(pipeline.publisher, 'channel', None),
                        'due_at': post.get('due_at'), 'published_at': receipt['published_at'] if receipt else None,
                        'x_url': receipt['external_url'] if receipt else None,
                        'delivery_verified': receipt is not None, 'observed_at': iso(now)}
            for key in ('task_id', 'task_status', 'error_code', 'requires_new_confirmation', 'requires_reconciliation', 'retry_after_seconds', 'reason'):
                if key in recorded:
                    snapshot[key] = recorded[key]
            with db.transaction():
                updated = db.execute(f'UPDATE {table(db)} SET result_json=?,updated_at=? '
                                     "WHERE id=? AND status='ready' AND result_json=?",
                                     (encoded(snapshot), iso(now), row['id'], row['result_json']))
                result['updated'] += updated.rowcount
        except (KeyError, TypeError, ValueError, WorkbenchError):
            result['invalid'] += 1
    return {**result, 'status': 'complete'}
