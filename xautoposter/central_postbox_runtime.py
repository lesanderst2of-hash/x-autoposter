"""Fixed root GitHub cleanup broker; business workers receive no write token.

Only a published, immutable postbox receipt can remove its exact Git paths.
Prepare creates unreachable objects; advancing the one fixed branch uses CAS.
Every phase has a durable root receipt before network writes. Unknown writes are
never replayed, including after a new task or a manager restart.
"""
from contextlib import closing
from datetime import timedelta
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import uuid

from .central_control import Store as Control, identity, iso, request_hash
from .central_maintenance import MaintenanceError, atomic_json, private_directory, validate_manager_role
from .github_postbox import GitHubClient, PostboxError, fingerprint
from .security import local_file_lock
from .util import parse_date, weighted_length
from .publication import publication_for
from .delivery_receipts import make_receipt, read_receipt

TOKEN_FILE = Path('/etc/xautoposter/postbox-github-write-token')
TARGET_FILE = Path('/etc/xautoposter/postbox-target.json')
PROVIDER_FILE = Path('/etc/xautoposter/central-provider.env')
RUNTIME_FILE = Path('/etc/xautoposter/central-runtime.env')
SETTINGS_FILE = Path('/var/lib/xautoposter/config/settings.json')
HEX = re.compile(r'[a-f0-9]{40}')
HASH = re.compile(r'[a-f0-9]{64}')
ACTOR = re.compile(r'[A-Za-z0-9@._:+-]{1,128}')
PHASES = frozenset({'prepare', 'advance'})


def _save(path, value):
    atomic_json(path, value)
    descriptor = os.open(path.parent, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _error(code='postbox_cleanup_invalid', *, unknown=False):
    raise PostboxError(code, unknown=unknown)


def _json(raw, *, limit=100000):
    if not isinstance(raw, str) or len(raw.encode()) > limit:
        _error()
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        _error()


def _sha(value, pattern=HEX):
    if not isinstance(value, str) or not pattern.fullmatch(value):
        _error()
    return value


def _target(value):
    if (not isinstance(value, dict) or set(value) != {'account_id', 'channel_id'}
            or any(not isinstance(v, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,256}', v) for v in value.values())):
        _error()
    return value


def _task_proof(db, task_id, kind, payload, now, *, historical=False, actor=None):
    """Read only independent task/operation/audit; never accept caller proof JSON."""
    identity(task_id)
    p = 'xcontrol.' if db.pg else ''
    rows = db.rows(f'SELECT t.id,t.kind,t.status,t.actor,t.payload_json,t.cancel_requested,'
        't.lease_expires_at,t.config_version,t.max_attempts,t.created_at,'
        'o.id AS operation_id,o.kind AS operation_kind,o.request_hash,o.response_json,'
        'o.created_at AS operation_at,a.actor AS audit_actor,a.kind AS audit_kind,a.created_at AS audit_at '
        f'FROM {p}central_tasks t JOIN {p}central_audit a ON a.target_id=t.id '
        f'JOIN {p}central_operations o ON o.id=a.operation_id WHERE t.id=?', (task_id,))
    if len(rows) != 1:
        _error('postbox_owner_proof_required')
    r = rows[0]
    owner = r['actor']
    if (r['kind'] != kind or _json(r['payload_json']) != payload or type(r['max_attempts']) is not int
            or r['max_attempts'] != 1 or type(r['config_version']) is not int or r['config_version'] < 1
            or not isinstance(owner, str) or not ACTOR.fullmatch(owner)
            or owner.startswith('system:') and not (kind == 'sync_postbox' and owner == 'system:planner')
            or actor is not None and owner != actor or r['audit_actor'] != owner
            or r['audit_kind'] not in (kind, 'enqueue_task') or r['operation_kind'] != 'enqueue_task'
            or r['request_hash'] != request_hash({'kind': kind, 'payload': payload,
                'config_version': r['config_version'], 'max_attempts': 1, 'actor': owner})
            or _json(r['response_json']) != {'operation_id': r['operation_id'], 'kind': 'enqueue_task',
                'accepted': True, 'task_id': task_id}
            or r['created_at'] != r['operation_at'] or r['created_at'] != r['audit_at']
            or parse_date(r['created_at']) > now + timedelta(seconds=5)):
        _error('postbox_owner_proof_required')
    identity(r['operation_id'])
    if not historical and (r['status'] != 'running' or r['cancel_requested'] not in (False, 0)
            or not r['lease_expires_at'] or parse_date(r['lease_expires_at']) <= now):
        _error('lease_lost')
    return r


def _owned_config(control, version):
    snapshot = control.config_version(version)
    # Bootstrap is closed by default; enabling root writes needs an immutable
    # human configuration operation, not a worker-created planner task alone.
    if (not snapshot.get('operation_id') or not isinstance(snapshot.get('actor'), str)
            or snapshot['actor'].startswith('system:')):
        _error('postbox_owner_proof_required')
    identity(snapshot['operation_id'])
    return snapshot['value']


def _paths(item, intent):
    source = 'inbox/' + identity(item['post_id'])
    files = _json(item['files_json'])
    if item['source_path'] != source or not isinstance(files, dict) or not 1 <= len(files) <= 6:
        _error()
    paths = {}
    for relative, metadata in files.items():
        if (not isinstance(relative, str) or len(relative) > 256 or '\\' in relative
                or str(PurePosixPath(relative)) != relative or PurePosixPath(relative).is_absolute()
                or any(part in ('.', '..', '') for part in relative.split('/'))
                or not isinstance(metadata, dict) or set(metadata) != {'sha', 'size', 'mode', 'type'}
                or metadata['mode'] != '100644' or metadata['type'] != 'blob'
                or type(metadata['size']) is not int or not 0 <= metadata['size'] <= 8_000_000):
            _error()
        _sha(metadata['sha'])
        paths[source + '/' + relative] = metadata
    if _json(intent['paths_json']) != paths:
        _error()
    return paths


def load_cleanup(db, cleanup_id, task_id, target, now):
    """One coherent read-only DB snapshot, verified again before every request."""
    identity(cleanup_id)
    identity(task_id)
    target = _target(target)
    p, core = ('xcontrol.', 'xautoposter.') if db.pg else ('', '')
    task = _task_proof(db, task_id, 'sync_postbox', {}, now)
    control = Control(db)
    config = control.config_state()
    if (config['status'] != 'applied' or config['applied_version'] != task['config_version']
            or config['desired_version'] != task['config_version']):
        _error('configuration_not_applied')
    cfg = _owned_config(control, task['config_version'])
    if cfg != config['applied'] or not cfg['postbox']['enabled'] or not cfg['postbox']['cleanup_after_upload']:
        _error('postbox_cleanup_disabled')
    switches = db.rows(f"SELECT module,desired_paused FROM {p}central_switches WHERE module IN ('global','postbox')")
    if {r['module'] for r in switches} != {'global', 'postbox'} or any(r['desired_paused'] not in (False, 0) for r in switches):
        _error('postbox_paused')
    intent = db.one(f'SELECT * FROM {p}central_postbox_cleanup WHERE id=?', (cleanup_id,))
    if not intent or intent['status'] not in ('pending', 'uncertain'):
        _error()
    item = db.one(f'SELECT post_id,revision,status,source_commit,source_path,files_json,text,content_hash,'
        f'accepted_json,core_post_id FROM {p}central_postbox_items WHERE post_id=? AND revision=?',
        (intent['post_id'], intent['revision']))
    if not item or item['status'] != 'accepted':
        _error()
    post = db.one('SELECT id,text,text_hash,evidence_json,review_mode,status,buffer_id,published_at '
        f'FROM {core}posts WHERE id=?', (item['core_post_id'],))
    marker = _json(item['accepted_json'])
    publication = _json(intent['publication_json'])
    text_hash = hashlib.sha256(item['text'].encode()).hexdigest()
    saved_receipt = read_receipt(post, target['account_id'], now=now) if post else None
    expected = {'delivery_receipt_hash':fingerprint(saved_receipt) if saved_receipt else None, 'core_post_id': item['core_post_id'], 'post_id': item['post_id'], 'revision': item['revision'],
        'content_hash': item['content_hash'], 'buffer_id': post['buffer_id'] if post else None,
        'published_at': post['published_at'] if post else None, 'target': target}
    if (not post or not saved_receipt or saved_receipt['channel_id'] != target['channel_id'] or post['status'] != 'published' or post['review_mode'] != 'github_postbox'
            or not post['buffer_id'] or not isinstance(post['published_at'], str)
            or parse_date(post['published_at']) > now or publication != expected
            or marker.get('post_id') != item['post_id'] or marker.get('revision') != item['revision']
            or marker.get('content_hash') != item['content_hash'] or marker.get('source_commit') != item['source_commit']
            or marker.get('text_hash') != text_hash or post['text_hash'] != text_hash or post['text'] != item['text']
            or marker.get('target') != target or _json(post['evidence_json']).get('github_postbox') != marker):
        _error()
    _sha(item['content_hash'], HASH)
    _sha(item['source_commit'])
    source_cfg = _owned_config(control, marker.get('config_version'))
    if (not source_cfg['postbox']['enabled']
            or marker.get('max_weighted_length') != source_cfg['postbox']['max_weighted_length']
            or weighted_length(item['text']) > source_cfg['postbox']['max_weighted_length']
            or publication_for(post, legacy_if_unpinned=True)['quote_id'] is not None):
        _error('postbox_owner_proof_required')
    if marker.get('owner') == 'system:postbox:' + str(marker['config_version']):
        if not source_cfg['postbox']['auto_accept'] or marker.get('command_task_id') is not None:
            _error('postbox_owner_proof_required')
    else:
        approval = _task_proof(db, marker.get('command_task_id'), 'approve_postbox',
            {'post_id': item['post_id'], 'expected_revision': item['revision']}, now,
            historical=True, actor=marker.get('owner'))
        if approval['config_version'] != marker['config_version']:
            _error('postbox_owner_proof_required')
    paths = _paths(item, intent)
    _sha(intent['expected_commit'])
    if intent['new_commit'] is not None:
        _sha(intent['new_commit'])
    binding = request_hash({'cleanup_id': cleanup_id, 'task_id': task_id, 'post_id': item['post_id'],
        'revision': item['revision'], 'expected_commit': intent['expected_commit'], 'paths': paths,
        'publication': publication, 'config_version': task['config_version'], 'target': target})
    content = {'post_id': item['post_id'], 'revision': item['revision'], 'content_hash': item['content_hash'],
        'text': item['text'], 'relative_files': _json(item['files_json']),
        'max_weighted_length': source_cfg['postbox']['max_weighted_length'],
        'automatic': marker.get('owner') == 'system:postbox:' + str(marker['config_version']),
        'published_at': post['published_at']}
    return {'config':cfg, 'content': content, 'post': post, 'target': target, 'publication': publication, 'saved_receipt':saved_receipt,
            'cleanup_id': cleanup_id, 'task_id': task_id, 'expected_commit': intent['expected_commit'],
            'new_commit': intent['new_commit'], 'intent_status': intent['status'], 'paths': paths, 'binding': binding}


class PostboxCleanupProxy:
    """Worker transport: requests contain three identifiers, never Git paths or tokens."""
    def __init__(self, maintenance, read_client, task, clock):
        self.maintenance, self.read_client, self.task, self.clock = maintenance, read_client, task, clock
        self.before_request = None
        self._pending = None

    def snapshot(self):
        if self.before_request and self.before_request() is False:
            _error('postbox_paused')
        return self.read_client.snapshot()

    def _rpc(self, phase, cleanup_id):
        if self.before_request and self.before_request() is False:
            _error('postbox_paused')
        task_id = self.task['id']
        payload = {'cleanup_id': identity(cleanup_id), 'task_id': identity(task_id), 'phase': phase}
        rid = str(uuid.uuid5(uuid.UUID(cleanup_id), 'postbox-cleanup:' + phase))
        try:
            value = self.maintenance.execute('postbox_cleanup', payload, self.clock(), request_id=rid)
        except MaintenanceError as error:
            _error('github_result_unknown' if error.code == 'external_result_unknown' else 'github_conflict' if error.code == 'github_conflict' else 'github_cleanup_unavailable',
                   unknown=error.code == 'external_result_unknown')
        if not isinstance(value, dict) or value.get('cleanup_id') != cleanup_id or value.get('phase') != phase:
            _error('github_result_unknown', unknown=True)
        return value

    def prepare_removal(self, paths, expected_commit, operation_id):
        _sha(expected_commit)
        if not isinstance(paths, list) or not paths or len(paths) > 6:
            _error()
        value = self._rpc('prepare', operation_id)
        proposed = _sha(value.get('new_commit'))
        self._pending = (operation_id, expected_commit, proposed)
        return proposed

    def advance(self, expected_commit, new_commit):
        if not self._pending or self._pending[1:] != (expected_commit, new_commit):
            _error()
        cleanup_id = self._pending[0]
        value = self._rpc('advance', cleanup_id)
        if value.get('new_commit') != new_commit:
            _error('github_result_unknown', unknown=True)


class PostboxCleanupBroker:
    def __init__(self, *, receipts, database_factory, github_factory, target_loader,
                 clock, role_validator=validate_manager_role, publication_reader=None, reserve_callback=None):
        self.receipts = private_directory(receipts)
        self.database_factory, self.github_factory = database_factory, github_factory
        self.target_loader, self.clock, self.role_validator = target_loader, clock, role_validator
        self.publication_reader, self.reserve_callback = publication_reader, reserve_callback

    def capabilities(self):
        return {'configured': callable(self.publication_reader) and callable(self.reserve_callback),
                'scope': 'published_postbox_files_only', 'arbitrary_paths': False,
                'buffer_receipt_check': 'shared_existing_request_budget'}

    def _load(self, payload, db):
        with db.transaction():
            if db.pg:
                db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            return load_cleanup(db, payload['cleanup_id'], payload['task_id'], self.target_loader(), self.clock())

    def _live(self, db, payload, proof):
        p, core = ('xcontrol.','xautoposter.') if db.pg else ('','')
        # One autocommit SELECT per external request. No SQL transaction spans
        # GitHub or Buffer I/O; immutable authority is fully checked per phase.
        row = db.one('SELECT t.status AS task_status,t.cancel_requested,t.lease_expires_at,t.config_version,'
            'c.desired_version,c.applied_version,c.applied_json,g.desired_paused AS global_paused,'
            's.desired_paused AS postbox_paused,k.status AS cleanup_status,k.expected_commit,k.new_commit,'
            'p.status AS post_status,p.text_hash,p.buffer_id,p.published_at,p.text AS post_text '
            f'FROM {p}central_tasks t JOIN {p}central_config c ON c.id=1 '
            f"JOIN {p}central_switches g ON g.module='global' JOIN {p}central_switches s ON s.module='postbox' "
            f'JOIN {p}central_postbox_cleanup k ON k.id=? JOIN {p}central_postbox_items i '
            'ON i.post_id=k.post_id AND i.revision=k.revision '
            f'JOIN {core}posts p ON p.id=i.core_post_id WHERE t.id=?',
            (payload['cleanup_id'],payload['task_id']))
        if (not row or row['task_status'] != 'running' or row['cancel_requested'] not in (False,0)
                or not row['lease_expires_at'] or parse_date(row['lease_expires_at']) <= self.clock()
                or row['global_paused'] not in (False,0) or row['postbox_paused'] not in (False,0)
                or row['config_version'] != row['desired_version'] or row['config_version'] != row['applied_version']
                or _json(row['applied_json']) != proof['config'] or row['cleanup_status'] not in ('pending','uncertain')
                or row['expected_commit'] != proof['expected_commit'] or row['new_commit'] != proof['new_commit']
                or row['post_status'] != 'published' or row['post_text'] != proof['content']['text']
                or row['text_hash'] != proof['post']['text_hash'] or row['buffer_id'] != proof['post']['buffer_id']
                or row['published_at'] != proof['post']['published_at']):
            _error('postbox_paused')
        return True

    @staticmethod
    def _original(client, snapshot, proof):
        if snapshot['commit_sha'] != proof['expected_commit']:
            _error('github_conflict')
        paths = proof['paths']
        if any(snapshot['files'].get(path) != meta for path, meta in paths.items()):
            _error()
        content = proof['content']
        relative = content['relative_files']
        if not {'manifest.json', 'post.md'} <= set(relative):
            _error()
        raw = client.blob(relative['manifest.json']['sha'], 16000)
        manifest = _json(raw.decode('utf-8'), limit=16000)
        text = client.blob(relative['post.md']['sha'], 100000).decode('utf-8')
        if (not isinstance(manifest, dict)
                or set(manifest) != {'version','post_id','revision','created_at','expires_at','ready','images'}
                or type(manifest['version']) is not int or manifest['version'] != 1
                or manifest['post_id'] != content['post_id'] or manifest['revision'] != content['revision']
                or type(manifest['revision']) is not int or type(manifest['ready']) is not bool
                or content['automatic'] and manifest['ready'] is not True
                or not isinstance(manifest['images'], list) or len(manifest['images']) > 4
                or parse_date(manifest['created_at']) > parse_date(content['published_at']) + timedelta(minutes=5)
                or parse_date(manifest['expires_at']) < parse_date(content['published_at'])
                or text != content['text'] or weighted_length(text) > content['max_weighted_length']
                or fingerprint({'manifest':manifest,'files':relative,'text':text}) != content['content_hash']):
            _error()
        image_paths = []
        for image in manifest['images']:
            if (not isinstance(image, dict) or set(image) != {'path','alt_text'}
                    or not isinstance(image['alt_text'], str) or len(image['alt_text']) > 1000
                    or not isinstance(image['path'], str)
                    or not re.fullmatch(r'images/[A-Za-z0-9][A-Za-z0-9_.-]{0,100}\.(?:png|jpg|jpeg|webp)', image['path'])):
                _error()
            image_paths.append(image['path'])
        if len(set(image_paths)) != len(image_paths) or set(relative) != {'manifest.json','post.md',*image_paths}:
            _error()
        shared = {v['sha'] for p, v in paths.items() if '/images/' in p}
        if any(v['sha'] in shared for p, v in snapshot['files'].items() if p not in paths):
            _error()

    @staticmethod
    def _proposed(client, proposed, snapshot, proof):
        record = client.request('GET', '/git/commits/' + _sha(proposed))
        if (record.get('sha') != proposed or [p.get('sha') for p in record.get('parents', [])] != [proof['expected_commit']]
                or not isinstance(record.get('message'), str)
                or record['message'].rstrip('\n') != 'postbox cleanup ' + proof['cleanup_id']):
            _error()
        actual = client.snapshot_at(proposed)
        expected = {p: v for p, v in snapshot['files'].items() if p not in proof['paths']}
        if actual['commit_sha'] != proposed or actual['files'] != expected:
            _error()

    def _publication(self, proof):
        stable_publication = {k:v for k,v in proof['publication'].items() if k != 'delivery_receipt_hash'}
        stable_publication['published_at'] = iso(parse_date(stable_publication['published_at']))
        publication_hash = request_hash({'publication':stable_publication,
            'text_hash':hashlib.sha256(proof['content']['text'].encode()).hexdigest()})
        item_key = request_hash({k:proof['publication'][k] for k in ('post_id','revision','target')})
        path = self.receipts / ('publication-' + item_key + '.json')
        if path.exists():
            cached = _json(path.read_text())
            if cached.get('status') == 'confirmed':
                if cached.get('publication_hash') != publication_hash or not isinstance(cached.get('receipt'),dict):
                    _error('postbox_publication_unverified')
                projected = dict(proof['post'])
                evidence = _json(projected['evidence_json'])
                evidence['delivery_receipt'] = cached['receipt']
                projected['evidence_json'] = json.dumps(evidence)
                receipt = read_receipt(projected, proof['target']['account_id'], now=self.clock())
                if (not receipt or receipt['channel_id'] != proof['target']['channel_id']
                        or any(receipt[key] != proof['saved_receipt'][key] for key in
                            ('account_id','channel_id','buffer_id','x_id','external_url','published_at','text_hash','quote_id'))):
                    _error('postbox_publication_unverified')
                return
            if cached.get('status') != 'uncertain' or cached.get('last_cleanup_id') == proof['cleanup_id']:
                _error('postbox_publication_unverified')
            # A later explicit cleanup attempt may re-query read-only provider
            # evidence, with a fresh shared budget reservation. Its UUID is not
            # permission to replay an uncertain Git ref mutation.
        if not callable(self.publication_reader) or not callable(self.reserve_callback):
            _error('postbox_publication_unverified')
        # Unknown reads remain consumed. Only a different persisted cleanup
        # attempt may retry this read; the original phase is never re-issued.
        record = {'publication_hash':publication_hash,'status':'uncertain','last_cleanup_id':proof['cleanup_id'],
            'receipt':None,'created_at':iso(self.clock())}
        _save(path, record)
        self.reserve_callback(self.clock())
        remote = self.publication_reader(proof['post']['buffer_id'], proof['target'], self.clock())
        if not isinstance(remote, dict) or remote.get('id') != proof['post']['buffer_id']:
            _error('postbox_publication_unverified')
        receipt = make_receipt(proof['post'], remote, channel_id=proof['target']['channel_id'],
            account_id=proof['target']['account_id'], now=self.clock())
        if (not receipt or receipt['quote_id'] is not None or any(receipt[key] != proof['saved_receipt'][key]
                for key in ('account_id','channel_id','buffer_id','x_id','external_url','published_at','text_hash','quote_id'))):
            _error('postbox_publication_unverified')
        record.update(status='confirmed',receipt=receipt)
        _save(path, record)

    def handle(self, request, now):
        rid = identity(request.get('id'))
        payload = request.get('payload')
        if (request.get('kind') != 'postbox_cleanup' or not isinstance(payload, dict)
                or set(payload) != {'cleanup_id', 'task_id', 'phase'} or payload['phase'] not in PHASES):
            raise MaintenanceError('invalid_task_payload')
        identity(payload['cleanup_id'])
        identity(payload['task_id'])
        expected_id = str(uuid.uuid5(uuid.UUID(payload['cleanup_id']), 'postbox-cleanup:' + payload['phase']))
        if rid != expected_id:
            raise MaintenanceError('invalid_task_payload')
        if set(request) != {'id', 'kind', 'payload', 'at'} or not isinstance(request['at'], str):
            raise MaintenanceError('invalid_task_payload')
        if request.get('at'):
            try:
                if not -5 <= (now - parse_date(request['at'])).total_seconds() <= 60:
                    _error('lease_lost')
            except (ValueError, TypeError):
                raise MaintenanceError('lease_lost') from None
        try:
            with closing(self.database_factory()) as db:
                self.role_validator(db)
                if db.pg:
                    db.execute('SET default_transaction_read_only=on')
                return self._execute(request, now, db)
        except MaintenanceError:
            raise
        except Exception:
            raise MaintenanceError('capability_unavailable') from None

    def _execute(self, request, now, db):
        rid, payload = request['id'], request['payload']
        proof = self._load(payload, db)
        path = self.receipts / (payload['cleanup_id'] + '.' + payload['phase'] + '.json')
        with local_file_lock(self.receipts / 'postbox-cleanup.lock') as acquired:
            if not acquired:
                return {'id': rid, 'status': 'uncertain', 'error_code': 'external_result_unknown', 'result': None}
            if path.exists():
                receipt = _json(path.read_text())
                if receipt.get('binding') != proof['binding']:
                    raise MaintenanceError('idempotency_conflict')
                return {'id': rid, **{k: receipt[k] for k in ('status', 'error_code', 'result')}}
            if payload['phase'] == 'advance' and proof['intent_status'] == 'uncertain':
                # A missing root journal cannot authorize replay of an already
                # uncertain branch mutation, even if HEAD happens to look old.
                return {'id': rid, 'status': 'uncertain', 'error_code': 'external_result_unknown', 'result': None}
            receipt = {'binding': proof['binding'], 'status': 'uncertain', 'error_code': 'external_result_unknown',
                       'result': None, 'created_at': iso(now)}
            _save(path, receipt)
            try:
                def guard():
                    return self._live(db, payload, proof)
                client = self.github_factory()
                client.before_request = guard
                original_request = client.request
                def guarded_request(method, endpoint, body=None, **options):
                    if method == 'POST' and endpoint == '/graphql':
                        if self._load(payload, db)['binding'] != proof['binding']:
                            _error()
                    return original_request(method, endpoint, body, **options)
                client.request = guarded_request
                snapshot = client.snapshot()
                self._original(client, snapshot, proof)
                self._publication(proof)
                if payload['phase'] == 'prepare':
                    if proof['new_commit'] is not None:
                        _error()
                    proposed = client.prepare_removal(list(proof['paths']), proof['expected_commit'], payload['cleanup_id'])
                    self._proposed(client, proposed, snapshot, proof)
                else:
                    proposed = proof['new_commit']
                    prepared = self.receipts / (payload['cleanup_id'] + '.prepare.json')
                    previous = _json(prepared.read_text())
                    if (previous.get('binding') != proof['binding'] or previous.get('status') != 'succeeded'
                            or previous.get('result', {}).get('new_commit') != proposed):
                        _error()
                    self._proposed(client, proposed, snapshot, proof)
                    # The client invokes guard again at the exact GraphQL CAS.
                    client.advance(proof['expected_commit'], proposed)
                    observed = client.snapshot()
                    if observed['commit_sha'] != proposed:
                        _error('github_result_unknown', unknown=True)
                receipt.update(status='succeeded', error_code=None,
                    result={'cleanup_id': payload['cleanup_id'], 'phase': payload['phase'], 'new_commit': proposed})
            except BaseException as error:
                if isinstance(error, (KeyboardInterrupt, SystemExit)):
                    raise
                # A failed advance can have committed even if its response was
                # malformed. Preserve unknown; only readonly snapshot resolves it.
                conflict = getattr(error, 'code', '') == 'github_conflict'
                unknown = payload['phase'] == 'advance' and not conflict or getattr(error, 'unknown', False)
                receipt.update(status='uncertain' if unknown else 'failed',
                    error_code='external_result_unknown' if unknown else 'github_conflict' if conflict else 'capability_unavailable', result=None)
            _save(path, receipt)
            return {'id': rid, **{k: receipt[k] for k in ('status', 'error_code', 'result')}}


def _selected_env(path, names):
    from .central_credentials import _private_file
    result = {}
    for line in _private_file(path).decode('ascii').splitlines():
        if not line or line.startswith('#'):
            continue
        key, separator, value = line.partition('=')
        if key not in names:
            continue
        if not separator or key in result or not value:
            _error('postbox_cleanup_unconfigured')
        result[key] = value
    if set(result) != set(names):
        _error('postbox_cleanup_unconfigured')
    return result


def buffer_limits():
    path = SETTINGS_FILE
    if path.is_symlink() or any(p.is_symlink() for p in path.parents):
        _error('postbox_cleanup_unconfigured')
    for parent in (path.parent,*path.parents):
        info=parent.stat()
        if info.st_uid not in (0,997) or info.st_mode & 0o022:
            _error('postbox_cleanup_unconfigured')
    descriptor=os.open(path,os.O_RDONLY|getattr(os,'O_NOFOLLOW',0))
    try:
        info=os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid not in (0,997)
                or stat.S_IMODE(info.st_mode)!=0o600 or info.st_size>100000):
            _error('postbox_cleanup_unconfigured')
        config=_json(os.read(descriptor,100001).decode(),limit=100000)['buffer']
    finally:
        os.close(descriptor)
    return _request_limits(config)


def _request_limits(config):
    if not isinstance(config,dict) or 'monthly_request_budget' not in config:
        _error('postbox_cleanup_unconfigured')
    result=[]
    for key,hard in [('monthly_request_budget',2500),('daily_request_budget',90),('quarter_hour_request_budget',90)]:
        value=config.get(key,hard)
        if type(value) is not int or value<0:
            _error('postbox_cleanup_unconfigured')
        result.append(min(value,hard))
    return result


def reserve_buffer_read(now):
    from .central_runtime import validate_worker_role
    from .database import Database
    url = _selected_env(RUNTIME_FILE, {'CENTRAL_WORKER_DATABASE_URL'})['CENTRAL_WORKER_DATABASE_URL']
    if not url.startswith(('postgresql://','postgres://')):
        _error('postbox_cleanup_unconfigured')
    month,day,quarter=buffer_limits()
    with closing(Database(url)) as db:
        validate_worker_role(db)
        if db.cooldown('buffer',now):
            _error('postbox_budget_unavailable')
        # Same permanent api_usage ledger, transaction and advisory lock as
        # Buffer.query. No additional quota or manager-role write grant.
        return db.guarded_reserve('buffer','postbox_cleanup_receipt','',0,now,[
            (now-timedelta(days=30),month,'calls'),(now-timedelta(days=1),day,'calls'),
            (now-timedelta(minutes=15),quarter,'calls')])


def read_buffer_post(remote_id, target, now):
    from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
    from .buffer import FIELDS
    values = _selected_env(PROVIDER_FILE, {'BUFFER_API_KEY'})
    values.update(_selected_env(RUNTIME_FILE, {'BUFFER_ORGANIZATION_ID','BUFFER_CHANNEL_ID'}))
    if (values['BUFFER_CHANNEL_ID'] != target['channel_id'] or not re.fullmatch(r'[A-Za-z0-9._~+/=-]{8,4096}',values['BUFFER_API_KEY'])
            or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}',remote_id)):
        _error('postbox_cleanup_unconfigured')
    class RefuseRedirect(HTTPRedirectHandler):
        def redirect_request(self,*_args,**_kwargs):
            _error('postbox_publication_unverified')
    query = 'query($input:PostInput!){ post(input:$input){ '+FIELDS+' } }'
    raw = json.dumps({'query':query,'variables':{'input':{'id':remote_id}}}).encode()
    request = Request('https://api.buffer.com',data=raw,method='POST',headers={
        'Authorization':'Bearer '+values['BUFFER_API_KEY'],'Content-Type':'application/json',
        'User-Agent':'x-central-postbox-cleanup/1'})
    try:
        with build_opener(ProxyHandler({}),RefuseRedirect()).open(request,timeout=15) as response:
            if response.status != 200:
                _error('postbox_publication_unverified')
            payload = response.read(65537)
            if len(payload) > 65536:
                _error('postbox_publication_unverified')
            value = _json(payload.decode('utf-8'),limit=65536)
        if not isinstance(value,dict) or value.get('errors') or not isinstance(value.get('data'),dict):
            _error('postbox_publication_unverified')
        return value['data']['post']
    except Exception:
        _error('postbox_publication_unverified')


def build_postbox_cleanup(environ, *, receipts, clock):
    """No network in construction; fixed private administrator files only."""
    from .central_credentials import _private_file
    from .database import Database
    url = environ.get('CENTRAL_MANAGER_CONTROL_DATABASE_URL', '')
    if not isinstance(url, str) or not url.startswith(('postgres://', 'postgresql://')) or not TOKEN_FILE.exists() or not TARGET_FILE.exists():
        return None
    try:
        def token():
            value = _private_file(TOKEN_FILE).decode().strip()
            if not value or len(value) > 1024 or re.search(r'\s', value):
                _error()
            return value
        def target():
            return _target(_json(_private_file(TARGET_FILE).decode()))
        token()
        target()
        _selected_env(PROVIDER_FILE, {'BUFFER_API_KEY'})
        _selected_env(RUNTIME_FILE, {'CENTRAL_WORKER_DATABASE_URL','BUFFER_ORGANIZATION_ID','BUFFER_CHANNEL_ID'})
        buffer_limits()
        return PostboxCleanupBroker(receipts=receipts, database_factory=lambda: Database(url),
            github_factory=lambda: GitHubClient(token()), target_loader=target, clock=clock,
            publication_reader=read_buffer_post,reserve_callback=reserve_buffer_read)
    except Exception:
        return None
