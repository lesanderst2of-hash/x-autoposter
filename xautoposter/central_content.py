"""Social evidence and versioned content, reusing the original draft/post ledgers.

No constructor DDL, network, model invocation or implicit publication. All writes
use short transactions. Source payloads are data; never executable instructions.
"""
import json
import re
import uuid
from datetime import timedelta
from pathlib import Path

from .content_workbench import Store as DraftStore, encoded, sha, identity
from .security import public_url, sensitive
from .util import digest, iso, parse_date, weighted_length

PLATFORMS = frozenset({'xiaohongshu', 'zhihu', 'bilibili', 'x'})
HOSTS = {'xiaohongshu': ('xiaohongshu.com', 'xhslink.com'), 'zhihu': ('zhihu.com',),
         'bilibili': ('bilibili.com', 'b23.tv'), 'x': ('x.com', 'twitter.com')}


class ContentError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def fingerprint(value):
    return sha(encoded(value))


def source_identity(platform, external_id):
    if platform not in PLATFORMS or not isinstance(external_id, str) or not 1 <= len(external_id) <= 256:
        raise ContentError('invalid_source_identity')
    return platform + ':' + external_id


def zhihu_resource(source):
    from urllib.parse import urlsplit
    path = urlsplit(source.get('url', '')).path.rstrip('/')
    for kind, pattern in (('answer', r'(?:/question/\d+)?/answer/(\d+)'),
            ('question', r'/question/(\d+)'), ('article', r'/p/(\d+)'), ('zvideo', r'/zvideo/(\d+)')):
        match = re.fullmatch(pattern, path)
        if match:
            return kind, match.group(1)
    return path


def _date(value, code):
    date = parse_date(value)
    if date is None:
        raise ContentError(code)
    return date


def source_text(source):
    """Keep the description and actually returned transcript visibly distinct."""
    body = source.get('body', '')
    transcript = source.get('transcript')
    return body + ('\n[供应商返回的字幕文本]\n' + transcript if isinstance(transcript, str) and transcript.strip() else '')


def validate_draft(body, hashtags, claims, sources, *, maximum=280, maximum_tags=2):
    if (not isinstance(body, str) or not body.strip() or len(body) > 20000
            or re.search(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', body)
            or not isinstance(hashtags, list) or len(hashtags) > maximum_tags
            or any(not isinstance(t, str) or not re.fullmatch(r'#[\w\u4e00-\u9fff]{1,40}', t)
                   for t in hashtags) or len(set(hashtags)) != len(hashtags)
            or not isinstance(claims, list) or not claims or len(claims) > 64):
        raise ContentError('invalid_draft_content')
    originals = {s['id']: s for s in sources}
    for claim in claims:
        if (not isinstance(claim, dict) or set(claim) != {'statement', 'source_id', 'quote'}
                or any(not isinstance(v, str) or not v.strip() or len(v) > 4000
                       for v in claim.values()) or claim['source_id'] not in originals):
            raise ContentError('invalid_claim')
        original = originals[claim['source_id']]
        if claim['quote'].strip() not in (original.get('title', '') + '\n' + source_text(original)):
            raise ContentError('claim_quote_not_in_source')
    text = body.strip() + ('\n\n' + ' '.join(hashtags) if hashtags else '')
    if type(maximum) is not int or not 1 <= maximum <= 25000 or weighted_length(text) > maximum:
        raise ContentError('platform_length_exceeded')
    if sensitive({'body': body, 'hashtags': hashtags, 'claims': claims}):
        raise ContentError('sensitive_content')
    return text


class Store:
    def __init__(self, db):
        self.db = db
        self.prefix = 'xcontrol.' if db.pg else ''
        self.drafts = DraftStore(db)
        self.core_prefix = 'xautoposter.' if db.pg else ''

    def table(self, name):
        if name not in {'sources', 'source_revisions', 'metric_snapshots', 'collection_cursors',
                        'topics', 'evidence', 'draft_meta', 'content_audits', 'assets', 'asset_refs', 'topic_rules', 'discovery_hints'}:
            raise ContentError('invalid_table')
        return self.prefix + 'central_' + name

    def initialize_local(self):
        if self.db.pg:
            raise ContentError('explicit_production_migration_required')
        self.drafts.initialize_local()
        self.db.conn.executescript(Path(__file__).with_name('central_content_schema.sql').read_text())

    def put_sources(self, sources, now):
        """Upsert immutable text revisions; interactions are independent snapshots."""
        if not isinstance(sources, list) or len(sources) > 500:
            raise ContentError('invalid_source_batch')
        counts = {'new': 0, 'revised': 0, 'unchanged': 0}
        prepared = []
        for source in sources:
            if not isinstance(source, dict):
                raise ContentError('invalid_source')
            platform, external = source.get('platform'), source.get('external_id')
            sid = source_identity(platform, external)
            host = public_url(source.get('url'), resolve=False)
            if not any(host == h or host.endswith('.' + h) for h in HOSTS[platform]):
                raise ContentError('source_platform_url_mismatch')
            if (not isinstance(source.get('body'), str) or len(source['body']) > 100000
                    or not isinstance(source.get('title', ''), str)
                    or len(source.get('title', '')) > 2000 or sensitive(source)):
                raise ContentError('invalid_source')
            published = source.get('published_at')
            if published is not None and _date(published, 'source_date_invalid') > now + timedelta(minutes=5):
                raise ContentError('source_date_future')
            metrics = source.get('metrics', {})
            if not isinstance(metrics, dict) or any(v is not None and
                    (type(v) not in (int, float) or not 0 <= v <= 10**15) for v in metrics.values()):
                raise ContentError('invalid_metrics')
            stable = {k: v for k, v in source.items() if k not in {'metrics', 'observed_at', 'collected_at', 'id'}}
            stable['id'] = sid
            material = {k: stable.get(k) for k in ('id','platform','external_id','url','title','body',
                'author','published_at','content_type','transcript','status')}
            prepared.append((sid, stable, metrics, fingerprint(material)))
        with self.db.transaction():
            for sid, source, metrics, h in prepared:
                old = self.db.one(f'SELECT * FROM {self.table("sources")} WHERE id=?', (sid,))
                if old and source['platform'] == 'zhihu':
                    prior = self.db.one(f'SELECT payload_json FROM {self.table("source_revisions")} '
                        'WHERE source_id=? AND revision=?', (sid, old['current_revision']))
                    if not prior or zhihu_resource(json.loads(prior['payload_json'])) != zhihu_resource(source):
                        raise ContentError('source_identity_conflict')
                revision = old['current_revision'] if old else 0
                changed = old is None or old['content_hash'] != h
                if changed:
                    revision += 1
                status = 'blocked' if old and old['status'] == 'blocked' else source.get('status', 'active')
                if status not in {'active', 'deleted', 'unavailable', 'blocked'}:
                    raise ContentError('invalid_source_status')
                self.db.execute(f'INSERT INTO {self.table("sources")}(id,platform,external_id,current_revision,'
                    'content_hash,first_seen_at,observed_at,status) VALUES(?,?,?,?,?,?,?,?) '
                    'ON CONFLICT(id) DO UPDATE SET current_revision=excluded.current_revision,'
                    'content_hash=excluded.content_hash,observed_at=excluded.observed_at,status=excluded.status',
                    (sid, source['platform'], source['external_id'], revision, h,
                     old['first_seen_at'] if old else iso(now), iso(now), status))
                if changed:
                    self.db.execute(f'INSERT INTO {self.table("source_revisions")}'
                        '(source_id,revision,content_hash,payload_json,created_at) VALUES(?,?,?,?,?)',
                        (sid, revision, h, encoded(source), iso(now)))
                self.db.execute(f'INSERT INTO {self.table("metric_snapshots")}'
                    '(source_id,observed_at,metrics_json) VALUES(?,?,?) ON CONFLICT DO NOTHING',
                    (sid, iso(now), encoded(metrics)))
                counts['new' if not old else 'revised' if changed else 'unchanged'] += 1
        return counts

    def sources(self, *, limit=100, before=None, platform=None):
        if type(limit) is not int or not 1 <= limit <= 500 or platform is not None and platform not in PLATFORMS:
            raise ContentError('invalid_page')
        where, args = ['s.status=\'active\''], []
        if before:
            where.append('s.id>?')
            args.append(before)
        if platform:
            where.append('s.platform=?')
            args.append(platform)
        rows = self.db.rows(f'SELECT s.*,r.payload_json FROM {self.table("sources")} s JOIN '
            f'{self.table("source_revisions")} r ON r.source_id=s.id AND r.revision=s.current_revision '
            'WHERE ' + ' AND '.join(where) + ' ORDER BY s.id LIMIT ?', (*args, limit))
        result = []
        metrics_by_source = {}
        if rows:
            marks = ','.join('?' for _ in rows)
            samples = self.db.rows('SELECT source_id,observed_at,metrics_json FROM (SELECT source_id,'
                'observed_at,metrics_json,ROW_NUMBER() OVER (PARTITION BY source_id ORDER BY observed_at DESC) AS rn '
                f'FROM {self.table("metric_snapshots")} WHERE source_id IN ({marks})) bounded WHERE rn<=2 '
                'ORDER BY source_id,observed_at DESC', tuple(r['id'] for r in rows))
            for sample in samples:
                metrics_by_source.setdefault(sample['source_id'], []).append(sample)
        for r in rows:
            samples = metrics_by_source.get(r['id'], [])
            result.append({**json.loads(r['payload_json']), 'revision': r['current_revision'],
                'content_hash': r['content_hash'], 'observed_at': r['observed_at'],
                'metrics': json.loads(samples[0]['metrics_json']) if samples else {},
                'metric_history': [{'observed_at': m['observed_at'], 'metrics': json.loads(m['metrics_json'])}
                                   for m in reversed(samples)]})
        return result

    def cursor(self, scope, now):
        row = self.db.one(f'SELECT * FROM {self.table("collection_cursors")} WHERE scope=?', (scope,))
        return json.loads(row['cursor_json']) if row and _date(row['expires_at'], 'cursor_invalid') > now else None

    def save_cursor(self, scope, cursor, now, *, ttl_seconds=3600):
        if not isinstance(scope, str) or not 1 <= len(scope) <= 500 or sensitive(cursor):
            raise ContentError('invalid_cursor')
        self.db.execute(f'INSERT INTO {self.table("collection_cursors")}'
            '(scope,version,cursor_json,updated_at,expires_at) VALUES(?,1,?,?,?) '
            'ON CONFLICT(scope) DO UPDATE SET version=central_collection_cursors.version+1,'
            'cursor_json=excluded.cursor_json,updated_at=excluded.updated_at,expires_at=excluded.expires_at',
            (scope, encoded(cursor), iso(now), iso(now + timedelta(seconds=ttl_seconds))))

    def put_topic(self, topic_id, label, payload, now, *, expected_revision=None, status='active'):
        if not isinstance(topic_id, str) or not 1 <= len(topic_id) <= 256 or not isinstance(label, str) or not label.strip():
            raise ContentError('invalid_topic')
        if status not in {'active', 'blocked', 'pinned'} or sensitive(payload):
            raise ContentError('invalid_topic')
        with self.db.transaction():
            row = self.db.one(f'SELECT * FROM {self.table("topics")} WHERE id=?'
                              + (' FOR UPDATE' if self.db.pg else ''), (topic_id,))
            if (row['revision'] if row else None) != expected_revision:
                raise ContentError('revision_conflict')
            revision = (expected_revision or 0) + 1
            self.db.execute(f'INSERT INTO {self.table("topics")} '
                '(id,revision,label,status,payload_json,updated_at) VALUES(?,?,?,?,?,?) '
                'ON CONFLICT(id) DO UPDATE SET revision=excluded.revision,label=excluded.label,'
                'status=excluded.status,payload_json=excluded.payload_json,updated_at=excluded.updated_at',
                (topic_id, revision, label[:500], status, encoded(payload), iso(now)))
        return {'id': topic_id, 'revision': revision, 'status': status}

    def freeze_evidence(self, topic_id, expected_revision, source_ids, now, *, ttl_hours=24):
        if not isinstance(source_ids, list) or not 1 <= len(source_ids) <= 20 or len(set(source_ids)) != len(source_ids):
            raise ContentError('invalid_sources')
        with self.db.transaction():
            topic = self.db.one(f'SELECT * FROM {self.table("topics")} WHERE id=?', (topic_id,))
            if not topic or topic['revision'] != expected_revision or topic['status'] == 'blocked':
                raise ContentError('topic_changed')
            sources = []
            for sid in sorted(source_ids):
                row = self.db.one(f'SELECT s.*,r.payload_json FROM {self.table("sources")} s JOIN '
                    f'{self.table("source_revisions")} r ON r.source_id=s.id AND r.revision=s.current_revision '
                    'WHERE s.id=?', (sid,))
                if not row or row['status'] != 'active':
                    raise ContentError('source_unavailable')
                source = json.loads(row['payload_json'])
                published = _date(source.get('published_at'), 'source_date_unknown')
                if not source['body'].strip() or published > now or published + timedelta(hours=ttl_hours) <= now:
                    raise ContentError('source_incomplete_or_expired')
                sources.append({**source, 'revision': row['current_revision'], 'content_hash': row['content_hash']})
            expires = min(_date(s['published_at'], 'source_date_invalid') + timedelta(hours=ttl_hours) for s in sources)
            payload = {'version': 1, 'topic_id': topic_id, 'topic_revision': expected_revision,
                       'label': topic['label'], 'sources': sources, 'expires_at': iso(expires)}
            h = fingerprint(payload)
            eid = str(uuid.uuid5(uuid.NAMESPACE_URL, 'central-evidence:' + h))
            self.db.execute(f'INSERT INTO {self.table("evidence")}'
                '(id,topic_id,topic_revision,content_hash,payload_json,created_at,expires_at) '
                'VALUES(?,?,?,?,?,?,?) ON CONFLICT DO NOTHING',
                (eid, topic_id, expected_revision, h, encoded(payload), iso(now), iso(expires)))
        return {'id': eid, 'hash': h, **payload}

    def evidence(self, evidence_id, now, *, check_current=True):
        identity(evidence_id)
        row = self.db.one(f'SELECT * FROM {self.table("evidence")} WHERE id=?', (evidence_id,))
        if not row or fingerprint(json.loads(row['payload_json'])) != row['content_hash']:
            raise ContentError('evidence_integrity_failed')
        payload = json.loads(row['payload_json'])
        if _date(row['expires_at'], 'evidence_expired') <= now:
            raise ContentError('evidence_expired')
        if check_current:
            topic = self.db.one(f'SELECT revision,status FROM {self.table("topics")} WHERE id=?', (row['topic_id'],))
            if not topic or topic['revision'] != row['topic_revision'] or topic['status'] == 'blocked':
                raise ContentError('topic_changed')
            for source in payload['sources']:
                current = self.db.one(f'SELECT current_revision,content_hash,status FROM {self.table("sources")} WHERE id=?', (source['id'],))
                if (not current or current['current_revision'] != source['revision'] or
                        current['content_hash'] != source['content_hash'] or current['status'] != 'active'):
                    raise ContentError('source_changed')
        return {'id': row['id'], 'hash': row['content_hash'], **payload}

    def save_draft(self, *, evidence_id, body, hashtags, claims, config_hash, now,
                   draft_id=None, expected_revision=None, media=None, image_policy='none', maximum=280,
                   maximum_tags=2, generation=None, creation_id=None):
        evidence = self.evidence(evidence_id, now)
        text = validate_draft(body, hashtags, claims, evidence['sources'], maximum=maximum, maximum_tags=maximum_tags)
        if not isinstance(media or [], list) or len(media or []) > 1:
            raise ContentError('invalid_media')
        if image_policy not in {'none', 'optional', 'required'} or not isinstance(config_hash, str) or len(config_hash) != 64:
            raise ContentError('invalid_draft_config')
        meta = {'body': body.strip(), 'hashtags': hashtags, 'media': media or [],
                'image_policy': image_policy, 'text': text, 'maximum': maximum,
                'maximum_tags': maximum_tags, 'generation': generation}
        if sensitive(meta) or len(encoded(meta)) > 100000:
            raise ContentError('invalid_draft_content')
        with self.db.transaction():
            if draft_id:
                row = self.current(draft_id)
                if row['revision'] != expected_revision or row['status'] not in {'editing', 'rejected'} or row['frozen']:
                    raise ContentError('revision_conflict')
                revision = expected_revision + 1
                if self.db.execute(f'UPDATE {self.drafts.table("drafts")} SET current_revision=?,status=\'editing\','
                        'updated_at=?,reviewed_at=NULL,rejection_code=NULL WHERE id=? AND current_revision=? '
                        'AND approval_post_id IS NULL', (revision, iso(now), draft_id, expected_revision)).rowcount != 1:
                    raise ContentError('revision_conflict')
            else:
                if expected_revision is not None:
                    raise ContentError('revision_conflict')
                draft_id, revision = identity(creation_id) if creation_id else str(uuid.uuid4()), 1
                if self.db.one(f'SELECT id FROM {self.drafts.table("drafts")} WHERE id=?', (draft_id,)):
                    existing = self.current(draft_id)
                    if existing['evidence_id'] == evidence_id and existing['text'] == text:
                        return existing
                    raise ContentError('revision_conflict')
                brief_id = str(uuid.uuid4())
                raw = encoded({'version': 1, 'mode': 'central_evidence_v1', 'evidence_id': evidence_id,
                               'evidence_hash': evidence['hash']})
                self.db.execute(f'INSERT INTO {self.drafts.table("briefs")}'
                    '(id,version,source_job_id,policy_hash,source_digest,title,content_type,brief_json,created_at,expires_at) '
                    'VALUES(?,1,?,?,?,?,?,?,?,?)', (brief_id, draft_id, config_hash, sha(raw), evidence['label'],
                    'hotspot_explainer', raw, iso(now), evidence['expires_at']))
                self.db.execute(f'INSERT INTO {self.drafts.table("drafts")}'
                    '(id,brief_id,version,current_revision,status,created_at,updated_at) VALUES(?,?,1,1,\'editing\',?,?)',
                    (draft_id, brief_id, iso(now), iso(now)))
            self.db.execute(f'INSERT INTO {self.drafts.table("revisions")}'
                '(draft_id,version,body,claims_json,content_hash,producer,created_at) VALUES(?,?,?,?,?,\'console\',?)',
                (draft_id, revision, text, encoded(claims), sha(text), iso(now)))
            self.db.execute(f'INSERT INTO {self.table("draft_meta")}'
                '(draft_id,evidence_id,revision,payload_json,config_hash) VALUES(?,?,?,?,?) '
                'ON CONFLICT(draft_id) DO UPDATE SET evidence_id=excluded.evidence_id,revision=excluded.revision,'
                'payload_json=excluded.payload_json,config_hash=excluded.config_hash,approval_json=NULL',
                (draft_id, evidence_id, revision, encoded(meta), config_hash))
            for item in media or []:
                if not isinstance(item, dict) or not isinstance(item.get('asset_id'), str):
                    raise ContentError('invalid_media')
                self.asset(item['asset_id'])
                self.db.execute(f'INSERT INTO {self.table("asset_refs")}(asset_id,draft_id,revision) '
                    'VALUES(?,?,?) ON CONFLICT DO NOTHING', (item['asset_id'], draft_id, revision))
        return self.current(draft_id)

    def put_asset(self, asset, now):
        from .central_media_delivery import media_fingerprint
        value = media_fingerprint(asset)
        if sensitive(asset) or len(encoded(asset)) > 30000:
            raise ContentError('invalid_media')
        with self.db.transaction():
            old = self.db.one(f'SELECT fingerprint FROM {self.table("assets")} WHERE id=?', (asset['id'],))
            if old and old['fingerprint'] != value:
                raise ContentError('asset_integrity_failed')
            self.db.execute(f'INSERT INTO {self.table("assets")}(id,fingerprint,payload_json,created_at,updated_at) '
                'VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET payload_json=excluded.payload_json,updated_at=excluded.updated_at',
                (asset['id'], value, encoded(asset), iso(now), iso(now)))
        return asset

    def asset(self, asset_id):
        from .central_media_delivery import media_fingerprint
        row = self.db.one(f'SELECT * FROM {self.table("assets")} WHERE id=?', (asset_id,))
        if not row:
            raise ContentError('asset_not_found')
        asset = json.loads(row['payload_json'])
        if row['fingerprint'] != media_fingerprint(asset):
            raise ContentError('asset_integrity_failed')
        return asset

    def asset_referenced(self, asset_id):
        return self.db.one(f'SELECT asset_id FROM {self.table("asset_refs")} WHERE asset_id=? LIMIT 1', (asset_id,)) is not None

    def current(self, draft_id):
        identity(draft_id)
        row = self.drafts.current(draft_id)
        meta = self.db.one(f'SELECT * FROM {self.table("draft_meta")} WHERE draft_id=?', (draft_id,))
        if not meta or meta['revision'] != row['current_revision']:
            raise ContentError('draft_metadata_unavailable')
        payload = json.loads(meta['payload_json'])
        required = {'body','hashtags','media','image_policy','text','maximum','maximum_tags','generation'}
        if not isinstance(payload, dict) or set(payload) != required:
            raise ContentError('draft_metadata_integrity_failed')
        body, tags = payload['body'], payload['hashtags']
        if (not isinstance(body, str) or not isinstance(tags, list) or
                any(not isinstance(t, str) for t in tags)):
            raise ContentError('draft_metadata_integrity_failed')
        text = body.strip() + ('\n\n' + ' '.join(tags) if tags else '')
        if payload['text'] != text or row['body'] != text or row['content_hash'] != sha(text):
            raise ContentError('draft_metadata_integrity_failed')
        return {**payload, 'id': draft_id, 'revision': row['current_revision'], 'status': row['status'],
                'evidence_id': meta['evidence_id'], 'config_hash': meta['config_hash'],
                'frozen': bool(meta['frozen']), 'claims': json.loads(row['claims_json']),
                'content_hash': row['content_hash']}

    def audit(self, draft_id, expected_revision, result, policy_hash, now, *, audit_id=None):
        audit_id = identity(audit_id) if audit_id else str(uuid.uuid4())
        with self.db.transaction():
            # Serialize same-draft audit appends without holding SQL across the
            # model request. Old passes remain history; only the latest applies.
            if self.db.pg:
                self.db.one(f'SELECT id FROM {self.drafts.table("drafts")} WHERE id=? FOR UPDATE', (draft_id,))
            row = self.current(draft_id)
            self.evidence(row['evidence_id'], now)
            if (row['revision'] != expected_revision or row['status'] != 'editing' or row['frozen']
                    or not isinstance(result, dict) or type(result.get('passed')) is not bool
                    or sensitive(result) or len(encoded(result)) > 30000):
                raise ContentError('invalid_audit')
            binding = fingerprint({'meta': row, 'evidence': row['evidence_id']})
            old = self.db.one(f'SELECT * FROM {self.table("content_audits")} WHERE id=?', (audit_id,))
            if old:
                if (old['draft_id'] != draft_id or old['revision'] != expected_revision or old['policy_hash'] != policy_hash
                        or old['content_hash'] != binding or old['result_json'] != encoded(result)):
                    raise ContentError('audit_idempotency_conflict')
            else:
                ordinal = self.db.one(f'SELECT COALESCE(MAX(ordinal),0)+1 AS n FROM {self.table("content_audits")} '
                    'WHERE draft_id=? AND revision=? AND policy_hash=?', (draft_id, expected_revision, policy_hash))['n']
                self.db.execute(f'INSERT INTO {self.table("content_audits")}'
                    '(id,ordinal,draft_id,revision,content_hash,policy_hash,result_json,created_at) VALUES(?,?,?,?,?,?,?,?)',
                    (audit_id, ordinal, draft_id, expected_revision, binding, policy_hash, encoded(result), iso(now)))
        return {'id': draft_id, 'revision': expected_revision, 'passed': result['passed']}

    def approve(self, draft_id, expected_revision, *, owner, policy_hash, target, now, command_task_id, lease_token, media_check=None, clock=None):
        """Owner approval inserts one intent into the original ready inventory."""
        if not isinstance(owner, str) or not owner or sensitive(owner) or not isinstance(target, dict) or set(target) != {'account_id', 'channel_id'} or not all(target.values()):
            raise ContentError('invalid_owner_or_target')
        identity(command_task_id)
        identity(lease_token)
        before = self.current(draft_id)
        media_receipt = None
        if before['media']:
            if not callable(media_check):
                raise ContentError('media_delivery_not_verified')
            package = self.evidence(before['evidence_id'], now)
            media_receipt = media_check(before, package, _date(package['expires_at'], 'evidence_expired'), now)
        else:
            from .content_media import IMAGE_DEPENDENCY
            if IMAGE_DEPENDENCY.search(before['body']):
                raise ContentError('text_depends_on_image')
        now = clock() if callable(clock) else now
        with self.db.transaction():
            command = self.db.one(f'SELECT * FROM {self.prefix}central_owner_approvals WHERE task_id=?', (command_task_id,))
            task = self.db.one(f'SELECT kind,status,lease_token,lease_expires_at,cancel_requested FROM '
                f'{self.prefix}central_tasks WHERE id=?' + (' FOR UPDATE' if self.db.pg else ''), (command_task_id,))
            if (not command or not task or command['actor'] != owner or command['draft_id'] != draft_id
                    or command['revision'] != expected_revision or command['account_id'] != target['account_id']
                    or command['channel_id'] != target['channel_id'] or task['kind'] != 'approve_draft'
                    or task['status'] != 'running' or task['lease_token'] != lease_token or task['cancel_requested']
                    or _date(task['lease_expires_at'], 'approval_lease_expired') <= now):
                raise ContentError('owner_approval_command_required')
            row = self.current(draft_id)
            previous = self.db.one(f'SELECT approval_json FROM {self.table("draft_meta")} WHERE draft_id=?', (draft_id,))
            prior = json.loads(previous['approval_json']) if previous and previous['approval_json'] else None
            if (row['status'] == 'approved' and prior and prior.get('command_task_id') == command_task_id
                    and prior['revision'] == expected_revision and prior['target'] == target and prior['owner'] == owner):
                post_id = str(uuid.uuid5(uuid.NAMESPACE_URL, 'central-draft:' + draft_id))
                post = self.db.one(f'SELECT status FROM {self.core_prefix}posts WHERE id=?', (post_id,))
                if post:
                    return {'id': draft_id, 'revision': expected_revision, 'post_id': post_id,
                            'status': post['status'], 'readback_verified': True}
            if fingerprint(before) != fingerprint(row):
                raise ContentError('revision_conflict')
            if row['revision'] != expected_revision or row['status'] != 'editing' or row['frozen']:
                raise ContentError('revision_conflict')
            evidence = self.evidence(row['evidence_id'], now)
            text = validate_draft(row['body'], row['hashtags'], row['claims'], evidence['sources'], maximum=row['maximum'], maximum_tags=row['maximum_tags'])
            audit = self.db.one(f'SELECT * FROM {self.table("content_audits")} '
                'WHERE draft_id=? AND revision=? AND policy_hash=? ORDER BY ordinal DESC LIMIT 1', (draft_id, expected_revision, policy_hash))
            if (not audit or not json.loads(audit['result_json']).get('passed') or audit['content_hash'] !=
                    fingerprint({'meta': row, 'evidence': row['evidence_id']})):
                raise ContentError('matching_independent_audit_required')
            if row['image_policy'] == 'required' and not row['media']:
                raise ContentError('required_image_not_ready')
            # Media metadata alone is never sufficient; the delivery adapter must
            # validate the actual asset and published URL before accepting media.
            if row['media'] and not media_receipt:
                raise ContentError('media_delivery_not_verified')
            post_id = str(uuid.uuid5(uuid.NAMESPACE_URL, 'central-draft:' + draft_id))
            approval = {'version': 1, 'draft_id': draft_id, 'revision': expected_revision,
                        'owner': owner, 'target': target, 'policy_hash': policy_hash,
                        'evidence_id': evidence['id'], 'evidence_hash': evidence['hash'],
                        'content_hash': row['content_hash'], 'approved_at': iso(now),
                        'draft_fingerprint': fingerprint(row), 'media': media_receipt, 'command_task_id': command_task_id}
            news = legacy_sources(evidence['sources'])
            payload = {'central_review': approval, 'policy_hash': policy_hash, 'news': news,
                       'claims': row['claims'], 'hashtags': row['hashtags'], 'media': media_receipt or []}
            core = self.core_prefix
            self.db.execute(f'INSERT INTO {core}topics(id,label,created_at) VALUES(?,?,?) ON CONFLICT DO NOTHING',
                            (evidence['topic_id'], evidence['label'], iso(now)))
            inserted = self.db.execute(f'INSERT INTO {core}posts(id,topic_id,text,text_hash,evidence_json,'
                'quality_score,value_score,review_mode,generated_at,expires_at,status,run_id,updated_at) '
                'VALUES(?,?,?,?,?,NULL,NULL,\'owner_manual\',?,?,\'ready\',?,?) ON CONFLICT DO NOTHING',
                (post_id, evidence['topic_id'], text, digest(text), encoded(payload), iso(now),
                 evidence['expires_at'], 'central:' + draft_id, iso(now))).rowcount
            if inserted != 1:
                raise ContentError('duplicate_event_or_content')
            changed = self.db.execute(f'UPDATE {self.drafts.table("drafts")} SET status=\'approved\','
                'approval_post_id=?,reviewed_at=?,updated_at=? WHERE id=? AND current_revision=? '
                'AND status=\'editing\'', (post_id, iso(now), iso(now), draft_id, expected_revision)).rowcount
            if changed != 1:
                raise ContentError('revision_conflict')
            self.db.execute(f'UPDATE {self.table("draft_meta")} SET approval_json=? WHERE draft_id=?',
                            (encoded(approval), draft_id))
        return {'id': draft_id, 'revision': expected_revision, 'post_id': post_id, 'status': 'ready'}


def legacy_sources(sources):
    return [{'id': s['id'], 'url': s['url'], 'title': s.get('title', ''), 'summary': source_text(s),
             'source_id': 'tikhub:' + s['platform'], 'published_at': s['published_at'],
             'publisher': (s.get('author', {}).get('handle') or s.get('author', {}).get('name') or s.get('author', {}).get('id') or 'unknown')
                if isinstance(s.get('author'), dict) else s.get('author', ''), 'trust': 0, 'primary_source': 0} for s in sources]


def central_policy_hash(pipeline, cfg):
    # Budgets, collection frequency and network timeouts do not change approved
    # editorial intent. Model/style/length/hashtag/image settings do.
    policy = {k: v for k, v in cfg['gemini'].items() if k not in {'rates', 'timeout_seconds', 'enabled'}}
    return fingerprint({'version': 1, 'legacy_policy': pipeline.policy_hash(), 'gemini': policy})


def approval_reason(pipeline, post, now):
    """Revalidate central review immediately before the original submit claim."""
    try:
        evidence = json.loads(post['evidence_json'])
        approval = evidence['central_review']
        store = Store(pipeline.db)
        from .central_control import Store as ControlStore
        from .central_config import validate_config
        configuration = ControlStore(pipeline.db).config_state()
        if not configuration['applied'] or configuration['status'] != 'applied':
            return 'Central configuration not applied'
        expected_policy = central_policy_hash(pipeline, validate_config(configuration['applied']))
        row = store.current(approval['draft_id'])
        frozen = store.evidence(approval['evidence_id'], now)
        meta = pipeline.db.one(f'SELECT approval_json FROM {store.table("draft_meta")} WHERE draft_id=?', (row['id'],))
        owner_command = pipeline.db.one(f'SELECT * FROM {store.prefix}central_owner_approvals WHERE task_id=?',
                                        (approval['command_task_id'],))
        approval_task = pipeline.db.one(f'SELECT cancel_requested,status FROM {store.prefix}central_tasks WHERE id=?',
                                        (approval['command_task_id'],))
        if approval_task and approval_task['status'] != 'succeeded':
            return 'Central approval receipt pending'
        if (not owner_command or not approval_task or approval_task['cancel_requested'] or approval_task['status'] == 'cancelled'
                or owner_command['actor'] != approval['owner'] or owner_command['draft_id'] != row['id']
                or owner_command['revision'] != row['revision'] or owner_command['account_id'] != approval['target']['account_id']
                or owner_command['channel_id'] != approval['target']['channel_id']):
            return 'Central owner approval command unavailable'
        if (evidence.get('claims') != row['claims'] or evidence.get('hashtags') != row['hashtags']
                or evidence.get('news') != legacy_sources(frozen['sources']) or evidence.get('media') != (approval.get('media') or [])):
            return 'Central publication evidence changed'
        target = {'account_id': getattr(pipeline.publisher, '_x_account_id', None),
                  'channel_id': getattr(pipeline.publisher, 'channel', None)}
        if (row['revision'] != approval['revision'] or row['status'] != 'approved' or row['frozen']
                or json.loads(meta['approval_json']) != approval or approval['target'] != target
                or approval['policy_hash'] != expected_policy
                or approval['content_hash'] != row['content_hash']
                or approval.get('draft_fingerprint') != fingerprint({**row, 'status': 'editing'}) or frozen['hash'] != approval['evidence_hash']
                or post['text'] != row['text'] or post['review_mode'] != 'owner_manual'
                or post['quality_score'] is not None or post['value_score'] is not None
                or post['id'] != str(uuid.uuid5(uuid.NAMESPACE_URL, 'central-draft:' + row['id']))):
            return 'Central approval changed or unavailable'
        validate_draft(row['body'], row['hashtags'], row['claims'], frozen['sources'], maximum=row['maximum'], maximum_tags=row['maximum_tags'])
        from .editorial import blocked, unsupported_trend_claim
        if blocked(post['text'] + ' ' + post.get('topic_label', ''), pipeline.cfg) or unsupported_trend_claim(post['text']):
            return 'Central editorial exclusion'
        return None
    except Exception:
        return 'Central evidence or approval unavailable'
