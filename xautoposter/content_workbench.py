"""Owner/ChatGPT original-post drafts; production authority stays with the worker.

Nothing here collects sources or publishes. The optional worker bridge consumes
existing ranked evidence, uses the existing independent audit and spend ledger,
and inserts only into the existing ready queue. Installation and enablement are
separate, explicit deployment operations. Unknown audits never retry themselves.
"""

import copy
import hashlib
import json
import os
import re
import uuid
from datetime import timedelta
from pathlib import Path

from .ai import AUDIT, RANK, BudgetExceeded, ContentResponseError, validate_schema
from .content_categories import CONTENT_TYPES, category_metadata
from .chat_selection import is_chat_pack, validate_chat_pack, validate_selection
from .content_strategy import WRITING_VERSION
from .media import prepare_media_evidence
from .project_supply import current_evidence_reason
from .publication import publication_for
from .quality import draft_check, eligible_clusters, review_passes
from .security import sensitive
from .transport import RemoteError
from .util import digest, iso, normalize, parse_date

VERSION = 1
MAX_BRIEF_BYTES = 400_000
MAX_BODY = 20_000
MAX_CLAIMS = 64
EDITABLE = frozenset({'editing', 'queued', 'rejected'})
BRIEF_FIELDS = frozenset({'version', 'news', 'cluster', 'writing_instructions',
                          'writing_context', 'content_strategy', 'source_job_id', 'policy_hash'})
RANK_FIELDS = tuple(RANK['properties']['clusters']['items']['required'])


class WorkbenchError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def enabled(environ=None):
    return (os.environ if environ is None else environ).get('CONTENT_WORKBENCH_ENABLED') == 'true'


def review_enabled(environ=None):
    return (os.environ if environ is None else environ).get('CONTENT_WORKBENCH_REVIEW_ENABLED') == 'true'


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def sha(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def identity(value):
    try:
        if str(uuid.UUID(value)) != value:
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise WorkbenchError('invalid_identifier') from None
    return value


def valid_content(body, claims, producer):
    if (not isinstance(body, str) or not 1 <= len(body) <= MAX_BODY
            or re.search(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', body)
            or not isinstance(claims, list) or len(claims) > MAX_CLAIMS
            or producer not in ('chatgpt', 'console')):
        raise WorkbenchError('invalid_draft_content')
    for claim in claims:
        if (not isinstance(claim, dict) or set(claim) != {'statement', 'source_id', 'quote'}
                or any(not isinstance(value, str) or not value.strip() or len(value) > 4000 for value in claim.values())
                or len(claim['source_id']) > 256):
            raise WorkbenchError('invalid_draft_content')
    if sensitive({'body': body, 'claims': claims}):
        raise WorkbenchError('sensitive_draft_content')


class Store:
    def __init__(self, db):
        self.db = db
        self.prefix = 'xstudio.' if db.pg else ''

    def table(self, name):
        if name not in ('briefs', 'drafts', 'revisions', 'operations'):
            raise ValueError('unknown_workbench_table')
        return self.prefix + 'studio_' + name

    def initialize_local(self):
        """Fixture/local initialization only. Never migrate production implicitly."""
        if self.db.pg:
            raise WorkbenchError('explicit_production_migration_required')
        self.db.conn.executescript(Path(__file__).with_name('content_workbench_schema.sql').read_text())

    def brief(self, brief_id, now):
        identity(brief_id)
        row = self.db.one(f'SELECT * FROM {self.table("briefs")} WHERE id=?', (brief_id,))
        if not row:
            raise WorkbenchError('brief_not_found')
        raw = row['brief_json']
        if not isinstance(raw, str) or len(raw.encode('utf-8')) > MAX_BRIEF_BYTES or sha(raw) != row['source_digest']:
            raise WorkbenchError('brief_integrity_failed')
        try:
            payload = json.loads(raw)
            if (not isinstance(payload, dict) or set(payload) != BRIEF_FIELDS
                    or payload['version'] != VERSION or row['version'] != VERSION
                    or payload['policy_hash'] != row['policy_hash']
                    or payload['source_job_id'] != row['source_job_id']
                    or not isinstance(payload['news'], list) or not payload['news']
                    or payload['cluster']['content_type'] != row['content_type']):
                raise ValueError
            if is_chat_pack(payload):
                validate_chat_pack(payload)
            else:
                validate_schema({key: payload['cluster'][key] for key in RANK_FIELDS},
                                RANK['properties']['clusters']['items'])
        except (KeyError, ValueError, TypeError):
            raise WorkbenchError('brief_integrity_failed') from None
        expires = parse_date(row['expires_at'])
        if not expires or expires <= now:
            raise WorkbenchError('brief_expired')
        return row, payload

    def _operation(self, operation_id, kind, request_hash):
        identity(operation_id)
        row = self.db.one(f'SELECT * FROM {self.table("operations")} WHERE id=?', (operation_id,))
        if not row:
            return None
        if row['kind'] != kind or row['request_hash'] != request_hash:
            raise WorkbenchError('idempotency_conflict')
        if row['status'] != 'complete':
            raise WorkbenchError('operation_unconfirmed')
        return json.loads(row['response_json'])

    def _remember(self, operation_id, kind, draft_id, request_hash, result, now):
        self.db.execute(f'INSERT INTO {self.table("operations")} '
                        '(id,kind,draft_id,request_hash,status,response_json,created_at,updated_at) '
                        "VALUES(?,?,?,?, 'complete',?,?,?)",
                        (operation_id, kind, draft_id, request_hash, encoded(result), iso(now), iso(now)))

    def save(self, *, brief_id, body, claims, producer, operation_id, now,
             draft_id=None, expected_revision=None, selection=None):
        """No scores, source overrides, approval fields or publication intent input."""
        identity(brief_id)
        valid_content(body, claims, producer)
        kind = 'revise' if draft_id else 'create'
        request_hash = sha(encoded({'brief_id': brief_id, 'body': body, 'claims': claims,
                                   'producer': producer, 'draft_id': draft_id, 'expected_revision': expected_revision,
                                   **({'selection': selection} if selection is not None else {})}))
        with self.db.transaction():
            if result := self._operation(operation_id, kind, request_hash):
                return result
            _, payload = self.brief(brief_id, now)
            if is_chat_pack(payload):
                validate_selection(selection, payload['news'])
                selected = set(selection['news_ids'])
                originals = {n['id']: n['title'] + ' ' + n['summary'] for n in payload['news']}
                if any(c['source_id'] not in selected or len(c['quote'].strip()) < 8
                       or c['quote'].strip() not in originals[c['source_id']] for c in claims):
                    raise WorkbenchError('manual_selection_evidence_invalid')
            elif selection is not None:
                raise WorkbenchError('manual_selection_not_expected')
            if any(claim['source_id'] not in {item['id'] for item in payload['news']} for claim in claims):
                raise WorkbenchError('unknown_source')
            if draft_id:
                identity(draft_id)
                if type(expected_revision) is not int or expected_revision < 1:
                    raise WorkbenchError('invalid_revision')
                row = self.db.one(f'SELECT * FROM {self.table("drafts")} WHERE id=?', (draft_id,))
                if not row or row['brief_id'] != brief_id or row['current_revision'] != expected_revision:
                    raise WorkbenchError('revision_conflict')
                if row['status'] not in EDITABLE or row['approval_post_id'] or row['status'] == 'unknown':
                    raise WorkbenchError('draft_locked')
                revision = expected_revision + 1
                updated = self.db.execute(f'UPDATE {self.table("drafts")} '
                    "SET current_revision=?,status='editing',updated_at=?,submitted_at=NULL,reviewed_at=NULL,"
                    'rejection_code=NULL,audit_usage_id=NULL WHERE id=? AND current_revision=? AND status=?',
                    (revision, iso(now), draft_id, expected_revision, row['status']))
                if updated.rowcount != 1:
                    raise WorkbenchError('revision_conflict')
            else:
                if expected_revision is not None:
                    raise WorkbenchError('invalid_revision')
                if self.db.one(f'SELECT id FROM {self.table("drafts")} WHERE brief_id=?', (brief_id,)):
                    raise WorkbenchError('draft_already_exists')
                draft_id, revision = str(uuid.uuid4()), 1
                self.db.execute(f'INSERT INTO {self.table("drafts")} '
                    '(id,brief_id,version,current_revision,status,created_at,updated_at) VALUES(?,?,1,1,\'editing\',?,?)',
                    (draft_id, brief_id, iso(now), iso(now)))
            self.db.execute(f'INSERT INTO {self.table("revisions")} '
                '(draft_id,version,body,claims_json,content_hash,producer,created_at) VALUES(?,?,?,?,?,?,?)',
                (draft_id, revision, body, encoded(claims), sha(body), producer, iso(now)))
            result = {'id': draft_id, 'revision': revision, 'status': 'editing'}
            if is_chat_pack(payload):
                result['selection'] = copy.deepcopy(selection)
                result['selection_origin'] = 'owner_chat_import'
            self._remember(operation_id, kind, draft_id, request_hash, result, now)
        return result

    def submit(self, *, draft_id, expected_revision, operation_id, now):
        identity(draft_id)
        if type(expected_revision) is not int or expected_revision < 1:
            raise WorkbenchError('invalid_revision')
        request_hash = sha(encoded({'draft_id': draft_id, 'expected_revision': expected_revision}))
        with self.db.transaction():
            if result := self._operation(operation_id, 'submit', request_hash):
                return result
            row = self.current(draft_id)
            if row['current_revision'] != expected_revision or row['status'] != 'editing':
                raise WorkbenchError('revision_conflict')
            _, payload = self.brief(row['brief_id'], now)
            if is_chat_pack(payload):
                raise WorkbenchError('manual_chat_draft_only')
            claims = json.loads(row['claims_json'])
            originals = {item['id']: item for item in payload['news']}
            if not claims or any(claim['source_id'] not in originals or len(claim['quote'].strip()) < 8
                    or claim['quote'].strip() not in (originals[claim['source_id']]['title'] + ' '
                                                     + originals[claim['source_id']]['summary'])
                    or not claim['statement'].strip() for claim in claims):
                raise WorkbenchError('claims_incomplete')
            update = self.db.execute(f'UPDATE {self.table("drafts")} '
                "SET status='queued',submitted_at=?,updated_at=? WHERE id=? AND current_revision=? AND status='editing'",
                (iso(now), iso(now), draft_id, expected_revision))
            if update.rowcount != 1:
                raise WorkbenchError('revision_conflict')
            result = {'id': draft_id, 'revision': expected_revision, 'status': 'queued'}
            self._remember(operation_id, 'submit', draft_id, request_hash, result, now)
        return result

    def current(self, draft_id):
        row = self.db.one(f'SELECT d.*,r.body,r.claims_json,r.content_hash,r.producer '
            f'FROM {self.table("drafts")} d JOIN {self.table("revisions")} r '
            'ON r.draft_id=d.id AND r.version=d.current_revision WHERE d.id=?', (draft_id,))
        if not row or sha(row['body']) != row['content_hash']:
            raise WorkbenchError('draft_integrity_failed')
        return row


def _recent(pipeline, now):
    return pipeline.db.recent_posts(now - timedelta(days=pipeline.cfg['retention']['dedup_days']))


def _cluster(pipeline, payload, now):
    if is_chat_pack(payload):
        raise WorkbenchError('manual_chat_draft_only')
    if payload['policy_hash'] != pipeline.content_config_hash():
        raise WorkbenchError('policy_changed')
    news = payload['news']
    required = {'id', 'source_id', 'url', 'title', 'summary', 'published_at',
                'trust', 'primary_source', 'publisher', 'title_hash'}
    if (any(not isinstance(item, dict) or not required <= set(item)
            or not isinstance(item['summary'], str) or not item['summary'].strip()
            or not parse_date(item['published_at']) or parse_date(item['published_at']) > now
            or pipeline.news_expiry(item) <= now for item in news)
            or sensitive(payload)):
        raise WorkbenchError('source_incomplete_or_expired')
    if current_evidence_reason(news, pipeline.cfg, now):
        raise WorkbenchError('project_evidence_changed')
    if pipeline.agent_evidence_reason(news, now):
        raise WorkbenchError('x_evidence_changed')
    raw = {key: payload['cluster'][key] for key in RANK_FIELDS}
    validate_schema(raw, RANK['properties']['clusters']['items'])
    selected = eligible_clusters([raw], news, pipeline.cfg, _recent(pipeline, now))
    if (len(selected) != 1 or selected[0]['topic_id'] != payload['cluster']['topic_id']
            or selected[0]['content_type'] not in CONTENT_TYPES):
        raise WorkbenchError('source_or_topic_no_longer_eligible')
    return selected[0]


def export_existing_briefs(pipeline, now, *, limit=20):
    """Freeze unused, already-ranked sources; never fetch or invent a rank score."""
    if type(limit) is not int or not 1 <= limit <= 50:
        raise WorkbenchError('invalid_limit')
    store = Store(pipeline.db)
    jobs = pipeline.db.rows("SELECT * FROM content_jobs WHERE status IN ('selected','drafted','complete') "
                            'AND config_hash=? AND expires_at>? ORDER BY created_at DESC LIMIT 50',
                            (pipeline.content_config_hash(), iso(now)))
    result = {'status': 'complete', 'briefs_created': 0, 'briefs_existing': 0,
              'candidates_rejected': 0, 'ai_calls': 0, 'collection_calls': 0}
    for job in jobs:
        try:
            saved = json.loads(job['payload_json'])
            clusters = saved.get('clusters', [])
            if not isinstance(clusters, list):
                raise ValueError
        except (ValueError, TypeError):
            result['candidates_rejected'] += 1
            continue
        for cluster in clusters:
            if result['briefs_created'] + result['briefs_existing'] >= limit:
                return result
            try:
                payload = {'version': VERSION, 'source_job_id': job['id'],
                    'policy_hash': pipeline.content_config_hash(),
                    'news': copy.deepcopy(cluster['news']),
                    'cluster': {key: cluster[key] for key in (*RANK_FIELDS, 'topic_id')},
                    'writing_context': copy.deepcopy(saved.get('writing_context', {})),
                    'content_strategy': copy.deepcopy(saved.get('content_strategy', {})),
                    'writing_instructions': '默认中文，简洁自然，以资料为依据。事实和判断分开；不编造亲测、数字或内幕。'
                        '正文不含网址或@提及。每条事实用 claims 的 statement/source_id/quote 指向此处完整来源；'
                        'quote 必须是来源原文。只交回正文与 claims，不提供评分、审核结论或发布命令。'}
                checked = _cluster(pipeline, payload, now)
                raw = encoded(payload)
                if len(raw.encode('utf-8')) > MAX_BRIEF_BYTES:
                    raise WorkbenchError('brief_too_large')
                expiry = min(parse_date(job['expires_at']), *(pipeline.news_expiry(item) for item in checked['news']))
                with pipeline.db.transaction():
                    inserted = pipeline.db.execute(f'INSERT INTO {store.table("briefs")} '
                        '(id,version,source_job_id,policy_hash,source_digest,title,content_type,brief_json,created_at,expires_at) '
                        'VALUES(?,1,?,?,?,?,?,?,?,?) ON CONFLICT(source_job_id,source_digest) DO NOTHING',
                        (str(uuid.uuid4()), job['id'], payload['policy_hash'], sha(raw), checked['label'],
                         checked['content_type'], raw, iso(now), iso(expiry))).rowcount
                result['briefs_created' if inserted == 1 else 'briefs_existing'] += 1
            except (WorkbenchError, ValueError, KeyError, TypeError):
                result['candidates_rejected'] += 1
    return result


def _finish(store, row, status, code, now, *, usage_id=None, post_id=None):
    changed = store.db.execute(f'UPDATE {store.table("drafts")} '
        'SET status=?,rejection_code=?,reviewed_at=?,updated_at=?,audit_usage_id=?,approval_post_id=? '
        "WHERE id=? AND current_revision=? AND status='auditing'",
        (status, code, iso(now), iso(now), usage_id, post_id, row['id'], row['current_revision']))
    if changed.rowcount != 1:
        raise WorkbenchError('review_revision_changed')


def _insert_ready(db, post, now):
    """Equivalent to Database.add_post, within the caller's atomic review commit."""
    db.execute('INSERT INTO topics(id,label,created_at) VALUES(?,?,?) ON CONFLICT DO NOTHING',
               (post['topic_id'], post['topic_label'], iso(now)))
    fields = ('id', 'topic_id', 'text', 'text_hash', 'evidence_json', 'quality_score', 'value_score',
              'generated_at', 'expires_at', 'status', 'run_id', 'updated_at')
    inserted = db.execute('INSERT INTO posts(' + ','.join(fields) + ') VALUES('
                         + ','.join('?' for _ in fields) + ') ON CONFLICT DO NOTHING',
                         tuple(post[key] for key in fields)).rowcount
    if inserted == 1:
        for news_id in post['news_ids']:
            db.execute('UPDATE news SET used=1 WHERE id=?', (news_id,))
    return inserted == 1


def review_one_locked(pipeline, now, run_id, *, publication_slots=()):
    """Called only while the existing publisher session lock is held.

    A recovered 'auditing' record becomes unknown, never a second model call.
    One explicit owner submission permits at most one independent audit. No
    rank/compose request is needed because the frozen source was already ranked.
    """
    store, db = Store(pipeline.db), pipeline.db
    result = {'status': 'empty', 'ai_calls': 0, 'ready_created': 0, 'publications': 0}
    with db.transaction():
        stale = db.execute(f'UPDATE {store.table("drafts")} '
            "SET status='unknown',rejection_code='audit_interrupted',updated_at=? WHERE status='auditing'", (iso(now),))
        if stale.rowcount:
            db.execute(f'UPDATE {store.table("operations")} SET status=\'unknown\',updated_at=? '
                f"WHERE kind='audit' AND status='running' AND draft_id IN (SELECT id FROM {store.table('drafts')} WHERE status='unknown')",
                (iso(now),))
            result.update(status='unknown', reason='audit_interrupted')
            return result
    if db.one(f'SELECT id FROM {store.table("drafts")} WHERE status=\'unknown\' LIMIT 1'):
        return {**result, 'status': 'unknown', 'reason': 'prior_audit_unconfirmed'}
    if db.paused()['paused']:
        return {**result, 'status': 'paused'}
    if not publication_slots:
        return {**result, 'status': 'no_available_slot'}
    row = db.one(f'SELECT id FROM {store.table("drafts")} WHERE status=\'queued\' ORDER BY submitted_at,id LIMIT 1')
    if not row:
        return result
    row = store.current(row['id'])
    with db.transaction():
        claimed = db.execute(f'UPDATE {store.table("drafts")} SET status=\'auditing\',updated_at=? '
            "WHERE id=? AND current_revision=? AND status='queued'", (iso(now), row['id'], row['current_revision']))
        if claimed.rowcount != 1:
            return {**result, 'status': 'changed'}
    operation_id, usage_id, audit_called = str(uuid.uuid4()), None, False
    try:
        brief, payload = store.brief(row['brief_id'], now)
        cluster = _cluster(pipeline, payload, now)
        due = publication_slots[0]
        if due >= parse_date(brief['expires_at']):
            raise WorkbenchError('expires_before_available_slot')
        claims = json.loads(row['claims_json'])
        valid_content(row['body'], claims, row['producer'])
        draft, reason = draft_check({'key': cluster['key'], 'body': row['body'], 'claims': claims,
                                    'content_type': cluster['content_type']}, cluster, pipeline.cfg, _recent(pipeline, now))
        if not draft:
            raise WorkbenchError('draft_' + reason)
        cited = {claim['source_id'] for claim in claims}
        lines = set(draft['text'].splitlines())
        prepared = prepare_media_evidence([item for item in cluster['news']
            if item['id'] in cited and item['url'] in lines], pipeline.cfg, now)
        prepared_news = {item['id']: item for item in prepared['news']}
        draft['cluster'] = {**cluster, 'news': [prepared_news.get(item['id'], item) for item in cluster['news']]}
        draft['_media_evidence'] = prepared
        recent = _recent(pipeline, now)
        if db.paused()['paused']:
            raise WorkbenchError('posting_paused')
        with db.transaction():
            db.execute(f'INSERT INTO {store.table("operations")} '
                '(id,kind,draft_id,request_hash,status,response_json,created_at,updated_at) '
                "VALUES(?,'audit',?,?,'running','{}',?,?)",
                (operation_id, row['id'], sha(encoded({'draft': row['id'], 'revision': row['current_revision']})),
                 iso(now), iso(now)))
        # Only the known official adapter can create a verifiable audit receipt.
        # Offline tests use a subclass with synthetic transport, not a bypass.
        from .ai import OpenAI
        if not isinstance(pipeline.ai, OpenAI):
            raise WorkbenchError('auditor_unavailable')
        pipeline.ai.last_usage_id = None
        audit_called = True
        reviews = pipeline.ai.audit([draft], recent, now)
        usage_id = pipeline.ai.last_usage_id
        result['ai_calls'] = int(usage_id is not None)
        receipt = db.one('SELECT * FROM api_usage WHERE id=?', (usage_id,)) if usage_id else None
        if (not receipt or receipt['provider'] != 'openai' or receipt['stage'] != 'audit'
                or receipt['model'] != pipeline.cfg['ai']['model']
                or receipt['result'] not in ('charged', 'charged_upper_bound')):
            raise ContentResponseError()
        validate_schema({'reviews': reviews}, AUDIT)
        if len(reviews) != 1 or reviews[0]['key'] != draft['key'] or not review_passes(reviews[0], pipeline.cfg):
            raise WorkbenchError('independent_audit_rejected')
        checked_at = pipeline.clock() if pipeline.clock else now
        _, payload = store.brief(row['brief_id'], checked_at)
        _cluster(pipeline, payload, checked_at)
        if db.paused()['paused']:
            raise WorkbenchError('posting_paused')
        if due < checked_at + timedelta(minutes=pipeline.cfg['schedule']['lead_minutes']):
            raise WorkbenchError('publication_slot_missed')
        if not draft_check({'key': cluster['key'], 'body': row['body'], 'claims': claims,
                            'content_type': cluster['content_type']}, cluster, pipeline.cfg,
                           _recent(pipeline, checked_at))[0]:
            raise WorkbenchError('draft_no_longer_eligible')
        evidence = {'policy_hash': pipeline.policy_hash(), 'claims': claims, 'news': draft['cluster']['news'],
                    'content_strategy': payload['content_strategy'], 'writing_version': WRITING_VERSION,
                    'media_selection': prepared['media_selection'],
                    'content_origin': {'mode': 'chat_workbench', 'draft_id': row['id'],
                        'revision': row['current_revision'], 'producer': row['producer'],
                        'brief_id': brief['id'], 'source_digest': brief['source_digest'],
                        'audit_usage_id': usage_id, 'chat_cost_status': 'unknown'}}
        for key in ('media', 'attachment_intent'):
            if key in prepared:
                evidence[key] = prepared[key]
        evidence['content_category'] = category_metadata(cluster['content_type'],
            publication_for({'text': draft['text'], 'evidence_json': evidence}))
        hotspot_ids = sorted({item['x_context']['hotspot_topic_id'] for item in cluster['news']
            if isinstance(item.get('x_context'), dict) and item['x_context'].get('hotspot_topic_id')})
        if hotspot_ids:
            evidence['hotspot_topic_ids'] = hotspot_ids
        post = {'id': str(uuid.uuid4()), 'topic_id': cluster['topic_id'], 'topic_label': cluster['label'],
            'text': draft['text'], 'text_hash': digest(normalize(draft['text'])), 'evidence_json': encoded(evidence),
            'quality_score': reviews[0]['quality_score'], 'value_score': cluster['value_score'],
            'generated_at': iso(checked_at), 'expires_at': brief['expires_at'], 'status': 'ready',
            'run_id': run_id, 'updated_at': iso(checked_at), 'news_ids': cluster['news_ids']}
        with db.transaction():
            current = store.current(row['id'])
            if current['status'] != 'auditing' or current['current_revision'] != row['current_revision']:
                raise WorkbenchError('review_revision_changed')
            if not _insert_ready(db, post, checked_at):
                raise WorkbenchError('already_covered')
            _finish(store, row, 'approved', None, checked_at, usage_id=usage_id, post_id=post['id'])
            result.update(status='approved', ready_created=1, draft_id=row['id'], post_id=post['id'],
                          audit_usage_id=usage_id)
            db.execute(f'UPDATE {store.table("operations")} SET status=\'complete\',response_json=?,updated_at=? WHERE id=?',
                       (encoded(result), iso(checked_at), operation_id))
        return result
    except (WorkbenchError, BudgetExceeded, ContentResponseError, RemoteError, OSError, ValueError) as error:
        usage_id = usage_id or (getattr(pipeline.ai, 'last_usage_id', None) if audit_called else None)
        result['ai_calls'] = int(usage_id is not None)
        if isinstance(error, WorkbenchError):
            code, state = error.code, 'expired' if 'expired' in error.code or 'expires_' in error.code else 'rejected'
        elif isinstance(error, BudgetExceeded):
            code, state = 'audit_budget_or_cooldown', 'rejected'
        elif isinstance(error, RemoteError) and error.status in (400, 401, 403, 404, 429):
            code, state = 'audit_rate_limited' if error.status == 429 else 'audit_permission_or_configuration', 'rejected'
        else:
            code, state = 'audit_result_unconfirmed', 'unknown'
        result.update(status=state, reason=code, draft_id=row['id'], audit_usage_id=usage_id)
        with db.transaction():
            _finish(store, row, state, code, now, usage_id=usage_id)
            db.execute(f'UPDATE {store.table("operations")} SET status=?,response_json=?,updated_at=? WHERE id=?',
                ('unknown' if state == 'unknown' else 'complete', encoded(result), iso(now), operation_id))
        return result


def worker_bridge(pipeline, now, run_id, *, publication_slots=(), environ=None):
    """Retain historical supplies, but never invoke the old paid audit hook.

    The standalone autoposter is a separate, unchanged pipeline. Chat-workbench
    drafts cannot turn its legacy review flag into a paid model call.
    """
    if not enabled(environ):
        return {'status': 'disabled', 'ai_calls': 0, 'ready_created': 0}
    if pipeline.db.paused()['paused']:
        return {'status': 'paused', 'ai_calls': 0, 'ready_created': 0}
    supplied = export_existing_briefs(pipeline, now)
    return {'status': 'manual_chat_only', 'ai_calls': 0, 'ready_created': 0, 'supply': supplied}
