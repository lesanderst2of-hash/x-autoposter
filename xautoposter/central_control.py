"""Durable central authority, commands, task leases and budget reservations.

Enablement and installation remain explicit. This store never migrates on
startup or calls an external provider. Executors check its current authority
immediately before each external action and persist observed outcomes separately.
"""

from datetime import UTC, timedelta
from functools import wraps
import hashlib
import json
import os
from pathlib import Path
import re
import uuid

from .central_config import ConfigError, safe_json, validate_config
from .util import parse_date

SCOPE = 'new_submissions_only'
HEARTBEAT_SECONDS = 90
MODULES = ('central_worker', 'console', 'authentication', 'api_access', 'database', 'postbox',
           'tikhub_xiaohongshu', 'tikhub_zhihu', 'tikhub_bilibili', 'tikhub_x', 'topics',
           'gemini_text', 'gemini_image', 'media', 'drafts', 'scheduler', 'publisher', 'buffer',
           'server', 'budget', 'configuration', 'deployment', 'backups', 'alerts', 'analytics', 'mcp')
IMPLEMENTED = frozenset({'central_worker', 'publisher', 'postbox'})
TASK_COLUMNS = ('id,kind,status,revision,attempt,created_at,updated_at,error_code,result_json,'
                'payload_json,actor,config_version,max_attempts,available_at,cancel_requested')
TASK_KINDS = frozenset({'diagnostic_snapshot', 'sync_postbox', 'approve_postbox', 'reject_postbox', 'collect_tikhub', 'build_topics', 'generate_text',
    'audit_text', 'generate_image', 'approve_draft', 'publish_inventory', 'publish_now', 'publish_studio', 'reconcile',
    'apply_config', 'connection_test', 'service_action', 'backup', 'verify_backup',
    'edit_draft', 'freeze_draft', 'cancel_local', 'host_media', 'review_image',
    'edit_topic', 'merge_topics', 'split_topic', 'block_source', 'set_runtime_pause',
    'edit_remote', 'cancel_remote', 'credential_change', 'release_preflight', 'deploy_release', 'rollback_release'})
EXTERNAL_TASKS = frozenset({'sync_postbox', 'approve_postbox', 'collect_tikhub', 'generate_text', 'audit_text', 'generate_image',
                          'publish_inventory', 'publish_now', 'publish_studio', 'service_action', 'backup', 'host_media', 'edit_remote', 'cancel_remote', 'credential_change', 'release_preflight', 'deploy_release', 'rollback_release'})
TASK_ERRORS = frozenset({'diagnostic_failed', 'task_failed', 'task_cancelled', 'external_result_unknown',
    'attempts_exhausted', 'configuration_invalid', 'configuration_not_applied', 'module_paused',
    'credentials_missing', 'budget_exceeded', 'provider_timeout', 'provider_rate_limited',
    'provider_rejected', 'provider_invalid_response', 'content_rejected', 'lease_lost',
    'capability_unavailable', 'central_control_unavailable'})
ERROR_CODES = frozenset({'invalid_identifier', 'invalid_revision', 'invalid_publication_state',
    'invalid_cursor', 'invalid_limit', 'invalid_lease', 'invalid_module', 'invalid_heartbeat',
    'invalid_task_result', 'revision_conflict', 'idempotency_conflict', 'task_not_found',
    'task_not_cancellable', 'lease_lost', 'central_control_unavailable',
    'explicit_production_migration_required', 'invalid_task_limit', 'explicit_local_database_required',
    'central_database_not_configured', 'central_configuration_invalid', 'config_version_not_found', 'invalid_actor',
    'invalid_task_kind', 'invalid_task_payload', 'invalid_task_result', 'invalid_configuration',
    'configuration_contains_secret', 'configuration_not_applied', 'invalid_budget', 'budget_exceeded',
    'reservation_conflict', 'reservation_not_found', 'invalid_action', 'task_not_retryable'}) | TASK_ERRORS


class CentralControlError(ValueError):
    def __init__(self, code):
        self.code = code if code in ERROR_CODES else 'central_control_unavailable'
        super().__init__(self.code)


def enabled(environ=None):
    return (os.environ if environ is None else environ).get('CENTRAL_CONTROL_ENABLED') == 'true'


def iso(value):
    return value.astimezone(UTC).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def request_hash(value):
    return hashlib.sha256(encoded(value).encode('utf-8')).hexdigest()


def identity(value):
    try:
        if not isinstance(value, str) or str(uuid.UUID(value)) != value:
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise CentralControlError('invalid_identifier') from None
    return value


def revision(value):
    if type(value) is not int or not 1 <= value <= 2_147_483_647:
        raise CentralControlError('invalid_revision')
    return value


def bounded(value, maximum, code, minimum=1):
    if type(value) is not int or not minimum <= value <= maximum:
        raise CentralControlError(code)
    return value


def safe(method):
    """SQL/driver exceptions must not become browser receipts or log messages."""
    @wraps(method)
    def wrapped(*args, **kwargs):
        try:
            return method(*args, **kwargs)
        except CentralControlError:
            raise
        except Exception:
            raise CentralControlError('central_control_unavailable') from None
    return wrapped


def public_task(row):
    """Expose validated private task data, never lease tokens or credentials."""
    if not row:
        raise CentralControlError('task_not_found')
    result = {key: row[key] for key in TASK_COLUMNS.split(',') if key not in ('result_json', 'payload_json')}
    result['result'] = None
    if row['result_json'] is not None and row['kind'] != 'diagnostic_snapshot':
        try:
            result['result'] = safe_json(json.loads(row['result_json']), limit=8192)
        except (ConfigError, ValueError):
            raise CentralControlError('invalid_task_result') from None
    elif row['result_json'] is not None:
        value = json.loads(row['result_json'])
        if (not isinstance(value, dict) or set(value) != {'kind', 'scope', 'database',
                'publication_revision', 'desired_paused', 'external_calls'}
                or value['kind'] != 'diagnostic_snapshot' or value['scope'] != 'central_control_only'
                or value['database'] != 'ok' or type(value['publication_revision']) is not int
                or value['publication_revision'] < 1 or type(value['desired_paused']) is not bool
                or type(value['external_calls']) is not int or value['external_calls'] != 0):
            raise CentralControlError('invalid_task_result')
        result['result'] = value
    for key in ('actor', 'config_version', 'max_attempts', 'available_at', 'cancel_requested'):
        if key in row:
            result[key] = row[key]
    if 'payload_json' in row:
        result['payload'] = json.loads(row['payload_json'])
    return result


def actor_identity(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9@._:+-]{1,128}', value):
        raise CentralControlError('invalid_actor')
    return value


class Store:
    def __init__(self, db):
        self.db = db
        self.prefix = 'xcontrol.' if db.pg else ''

    def table(self, name):
        if name not in ('control', 'operations', 'tasks', 'events', 'modules', 'switches',
                         'config', 'config_versions', 'audit', 'budget', 'owner_approvals'):
            raise CentralControlError('central_control_unavailable')
        return self.prefix + 'central_' + name

    def initialize_local(self):
        """Local/offline SQLite fixtures only; construction performs no DDL."""
        if self.db.pg:
            raise CentralControlError('explicit_production_migration_required')
        self.db.conn.executescript(Path(__file__).with_name('central_control_schema.sql').read_text())
        self.config_state()

    def _control(self, lock=False):
        row = self.db.one(f'SELECT * FROM {self.table("control")} WHERE id=1'
                          + (' FOR UPDATE' if lock and self.db.pg else ''))
        if (not row or row['desired_paused'] not in (0, 1) or row['revision'] < 1
                or (row['observed_revision'] is not None and row['observed_revision'] > row['revision'])):
            raise CentralControlError('central_control_unavailable')
        return row

    def _event(self, code, now, target_id=None, revision_value=None):
        row = self.db.one(f'UPDATE {self.table("control")} SET event_seq=event_seq+1 '
                          'WHERE id=1 RETURNING event_seq')
        self.db.execute(f'INSERT INTO {self.table("events")}(seq,code,target_id,revision,created_at) '
                        'VALUES(?,?,?,?,?)', (row['event_seq'], code, target_id, revision_value, iso(now)))

    def _operation(self, operation_id, kind, value_hash):
        row = self.db.one(f'SELECT kind,request_hash,response_json FROM {self.table("operations")} WHERE id=?',
                          (operation_id,))
        if not row:
            return None
        if row['kind'] != kind or row['request_hash'] != value_hash:
            raise CentralControlError('idempotency_conflict')
        return json.loads(row['response_json'])

    def _remember(self, operation_id, kind, value_hash, result, now):
        self.db.execute(f'INSERT INTO {self.table("operations")}'
            '(id,kind,request_hash,response_json,created_at) VALUES(?,?,?,?,?)',
            (operation_id, kind, value_hash, encoded(result), iso(now)))

    @safe
    def state(self, now):
        row = self._control()
        observed = parse_date(row['observed_at']) if row['observed_at'] else None
        current = row['observed_revision'] == row['revision'] and row['observed_paused'] == row['desired_paused']
        status = 'pending'
        if current and observed and timedelta(seconds=-5) <= now - observed <= timedelta(seconds=HEARTBEAT_SECONDS):
            status = 'observed'
        elif current and observed:
            status = 'stale'
        modules = {item['module']: item for item in self.db.rows(f'SELECT * FROM {self.table("modules")}')}
        return {'publication': {'scope': SCOPE, 'revision': row['revision'],
                    'desired_paused': bool(row['desired_paused']), 'updated_at': row['updated_at'],
                    'observed_revision': row['observed_revision'],
                    'observed_paused': None if row['observed_paused'] is None else bool(row['observed_paused']),
                    'observed_at': row['observed_at'], 'status': status},
                'modules': [self._module_state(module, modules.get(module), now) for module in MODULES],
                'tasks': [public_task(item) for item in self.db.rows(
                    f'SELECT {TASK_COLUMNS} FROM {self.table("tasks")} ORDER BY created_at DESC,id DESC LIMIT 50')],
                'event_cursor': row['event_seq'], 'switches': self.switches(now),
                'configuration': self.config_state(), 'budget': self.budget_state()}

    def _module_state(self, module, item, now):
        status, observed_at, error_code = 'unknown', None, None
        if item:
            observed_at, error_code = item['observed_at'], item['error_code']
            stamp = parse_date(observed_at)
            if stamp and now - stamp >= timedelta(seconds=-5):
                status = item['status'] if now - stamp <= timedelta(seconds=HEARTBEAT_SECONDS) else 'stale'
        details = safe_json(json.loads(item['details_json']), limit=4096) if item else {}
        if not isinstance(details, dict):
            raise CentralControlError('invalid_heartbeat')
        return {'module': module, 'implemented': module in IMPLEMENTED or item is not None, 'status': status,
                'observed_at': observed_at, 'error_code': error_code, 'details': details}

    @safe
    def set_publication(self, *, paused, expected_revision, operation_id, now, actor='owner:legacy'):
        identity(operation_id)
        revision(expected_revision)
        if type(paused) is not bool:
            raise CentralControlError('invalid_publication_state')
        actor_identity(actor)
        kind = 'set_publication'
        value_hash = request_hash({'kind': kind, 'expected_revision': expected_revision, 'paused': paused})
        with self.db.transaction():
            row = self._control(lock=True)
            if existing := self._operation(operation_id, kind, value_hash):
                return existing
            if row['revision'] != expected_revision:
                raise CentralControlError('revision_conflict')
            changed = self.db.execute(f'UPDATE {self.table("control")} '
                'SET revision=revision+1,desired_paused=?,updated_at=? WHERE id=1 AND revision=?',
                (int(paused), iso(now), expected_revision))
            if changed.rowcount != 1:
                raise CentralControlError('revision_conflict')
            result = {'operation_id': operation_id, 'kind': kind, 'accepted': True, 'scope': SCOPE,
                      'desired': {'revision': expected_revision + 1, 'paused': paused}}
            self._event('control_requested', now, revision_value=expected_revision + 1)
            self._remember(operation_id, kind, value_hash, result, now)
            self._audit(operation_id, actor, kind, now)
        return result

    @safe
    def publication_guard(self, now):
        """Called at the publisher boundary; this observation is not a remote cancellation."""
        with self.db.transaction():
            row = self._control(lock=True)
            self.db.execute(f'UPDATE {self.table("control")} '
                'SET observed_revision=?,observed_paused=?,observed_at=? WHERE id=1 AND revision=?',
                (row['revision'], row['desired_paused'], iso(now), row['revision']))
            if row['observed_revision'] != row['revision'] or row['observed_paused'] != row['desired_paused']:
                self._event('publication_observed', now, revision_value=row['revision'])
            self._heartbeat_locked('publisher', 'ok', now, None)
            switch_allowed = self._switch_guard_locked('publisher', now)
            configuration = self.db.one(f'SELECT desired_version,applied_version FROM {self.table("config")} WHERE id=1')
            config_allowed = configuration is not None and configuration['desired_version'] == configuration['applied_version']
            return not bool(row['desired_paused']) and switch_allowed and config_allowed

    @safe
    def enqueue_diagnostic(self, *, operation_id, now):
        identity(operation_id)
        kind, task_id = 'enqueue_diagnostic', str(uuid.uuid4())
        value_hash = request_hash({'kind': kind})
        with self.db.transaction():
            self._control(lock=True)
            if existing := self._operation(operation_id, kind, value_hash):
                return existing
            self.db.execute(f'INSERT INTO {self.table("tasks")}'
                '(id,kind,status,revision,attempt,created_at,updated_at) '
                "VALUES(?,'diagnostic_snapshot','queued',1,0,?,?)", (task_id, iso(now), iso(now)))
            result = {'operation_id': operation_id, 'kind': kind, 'accepted': True, 'task_id': task_id}
            self._event('diagnostic_queued', now, task_id, 1)
            self._remember(operation_id, kind, value_hash, result, now)
            self._audit(operation_id, 'owner:legacy', kind, now, task_id)
        return result

    @safe
    def task(self, task_id):
        identity(task_id)
        return public_task(self.db.one(f'SELECT {TASK_COLUMNS} FROM {self.table("tasks")} WHERE id=?', (task_id,)))

    @safe
    def cancel_task(self, *, task_id, expected_revision, operation_id, now, actor='owner:legacy'):
        identity(task_id)
        identity(operation_id)
        revision(expected_revision)
        actor_identity(actor)
        kind = 'cancel_task'
        value_hash = request_hash({'kind': kind, 'task_id': task_id, 'expected_revision': expected_revision})
        with self.db.transaction():
            self._control(lock=True)
            if existing := self._operation(operation_id, kind, value_hash):
                return existing
            row = self.db.one(f'SELECT {TASK_COLUMNS} FROM {self.table("tasks")} WHERE id=?', (task_id,))
            if not row:
                raise CentralControlError('task_not_found')
            if row['revision'] != expected_revision:
                raise CentralControlError('revision_conflict')
            if row['kind'] == 'publish_studio' or row['status'] != 'queued':
                raise CentralControlError('task_not_cancellable')
            changed = self.db.execute(f'UPDATE {self.table("tasks")} '
                "SET status='cancelled',revision=revision+1,error_code='task_cancelled',updated_at=? "
                "WHERE id=? AND status='queued' AND revision=?", (iso(now), task_id, expected_revision))
            if changed.rowcount != 1:
                raise CentralControlError('revision_conflict')
            result = {'operation_id': operation_id, 'kind': kind, 'accepted': True, 'task_id': task_id,
                      'revision': expected_revision + 1, 'status': 'cancelled'}
            self._event('task_cancelled', now, task_id, expected_revision + 1)
            self._remember(operation_id, kind, value_hash, result, now)
            self._audit(operation_id, actor, kind, now, task_id)
        return result

    @safe
    def request_cancel(self, *, task_id, expected_revision, operation_id, now, actor='owner:legacy'):
        """Request a checkpoint stop; never claim to cancel accepted HTTP work."""
        identity(task_id)
        identity(operation_id)
        actor_identity(actor)
        revision(expected_revision)
        kind = 'request_cancel'
        value_hash = request_hash({'kind': kind, 'task_id': task_id,
            'expected_revision': expected_revision, 'actor': actor})
        with self.db.transaction():
            self._control(lock=True)
            if existing := self._operation(operation_id, kind, value_hash):
                return existing
            row = self.db.one(f'SELECT {TASK_COLUMNS} FROM {self.table("tasks")} WHERE id=?', (task_id,))
            if not row:
                raise CentralControlError('task_not_found')
            if row['revision'] != expected_revision:
                raise CentralControlError('revision_conflict')
            if row['kind'] == 'publish_studio' or row['status'] not in ('queued', 'running'):
                raise CentralControlError('task_not_cancellable')
            queued = row['status'] == 'queued'
            if queued:
                self.db.execute(f'UPDATE {self.table("tasks")} SET status=\'cancelled\',revision=revision+1,'
                    'error_code=\'task_cancelled\',cancel_requested=1,updated_at=? WHERE id=? AND revision=?',
                    (iso(now), task_id, expected_revision))
            else:
                self.db.execute(f'UPDATE {self.table("tasks")} SET cancel_requested=1,revision=revision+1,'
                    'updated_at=? WHERE id=? AND revision=?', (iso(now), task_id, expected_revision))
            result = {'operation_id': operation_id, 'kind': kind, 'accepted': True, 'task_id': task_id,
                'revision': expected_revision + 1, 'status': 'cancelled' if queued else 'cancel_requested',
                'remote_cancelled': False}
            self._event('task_cancelled' if queued else 'task_cancel_requested', now, task_id, expected_revision + 1)
            self._remember(operation_id, kind, value_hash, result, now)
            self._audit(operation_id, actor, kind, now, task_id)
        return result

    def _recover_locked(self, now, limit):
        rows = self.db.rows(f'SELECT * FROM {self.table("tasks")} '
            "WHERE status='running' AND lease_expires_at<=? ORDER BY lease_expires_at,id LIMIT ?",
            (iso(now), limit))
        for row in rows:
            # Paid/network work may have reached its provider before a crash.
            # An expired lease cannot establish that no external effect occurred.
            uncertain = row['kind'] in EXTERNAL_TASKS
            exhausted = row['attempt'] >= row['max_attempts']
            cancelled = bool(row['cancel_requested']) and not uncertain
            status = 'uncertain' if uncertain else ('cancelled' if cancelled else ('failed' if exhausted else 'queued'))
            error = 'external_result_unknown' if uncertain else ('task_cancelled' if cancelled else ('attempts_exhausted' if exhausted else None))
            self.db.execute(f'UPDATE {self.table("tasks")} '
                'SET status=?,revision=revision+1,lease_token=NULL,lease_expires_at=NULL,updated_at=?,error_code=? '
                "WHERE id=? AND revision=? AND status='running' AND lease_expires_at<=?",
                (status, iso(now), error, row['id'], row['revision'], iso(now)))
            self._event('task_uncertain' if uncertain else ('task_cancelled' if cancelled else ('task_failed' if exhausted else 'task_recovered')),
                        now, row['id'], row['revision'] + 1)
            if row['kind'] == 'publish_studio':
                from .studio_publishing import task_receipt
                task_receipt(self.db, row, status, {}, error, now)
        return len(rows)

    @safe
    def recover_expired(self, now, limit=50):
        bounded(limit, 100, 'invalid_limit')
        with self.db.transaction():
            self._control(lock=True)
            return self._recover_locked(now, limit)

    @safe
    def claim(self, *, now, lease_seconds=30, kinds=None):
        if kinds is not None and (not isinstance(kinds, (list, tuple, set, frozenset))
                or not kinds or any(kind not in TASK_KINDS for kind in kinds)):
            raise CentralControlError('invalid_task_kind')
        bounded(lease_seconds, 300, 'invalid_lease', 5)
        with self.db.transaction():
            self._control(lock=True)
            self._recover_locked(now, 50)
            selected = sorted(set(kinds)) if kinds is not None else []
            kind_filter = ' AND kind IN (' + ','.join('?' for _ in selected) + ')' if selected else ''
            row = self.db.one(f'SELECT * FROM {self.table("tasks")} '
                "WHERE status='queued' AND available_at<=?" + kind_filter + ' ORDER BY created_at,id LIMIT 1',
                (iso(now), *selected))
            if not row:
                return None
            token = str(uuid.uuid4())
            self.db.execute(f'UPDATE {self.table("tasks")} '
                "SET status='running',revision=revision+1,attempt=attempt+1,lease_token=?,lease_expires_at=?,updated_at=? "
                "WHERE id=? AND status='queued' AND revision=?",
                (token, iso(now + timedelta(seconds=lease_seconds)), iso(now), row['id'], row['revision']))
            self._event('task_claimed', now, row['id'], row['revision'] + 1)
            claimed = self.db.one(f'SELECT * FROM {self.table("tasks")} WHERE id=?', (row['id'],))
            claimed['payload'] = json.loads(claimed['payload_json'])
            return claimed

    def _leased(self, task_id, lease_token, now):
        identity(task_id)
        identity(lease_token)
        row = self.db.one(f'SELECT * FROM {self.table("tasks")} WHERE id=?', (task_id,))
        if (not row or row['status'] != 'running' or row['lease_token'] != lease_token
                or not parse_date(row['lease_expires_at']) or parse_date(row['lease_expires_at']) <= now):
            raise CentralControlError('lease_lost')
        return row

    @safe
    def renew(self, *, task_id, lease_token, now, lease_seconds=30):
        bounded(lease_seconds, 300, 'invalid_lease', 5)
        with self.db.transaction():
            self._control(lock=True)
            row = self._leased(task_id, lease_token, now)
            self.db.execute(f'UPDATE {self.table("tasks")} '
                'SET revision=revision+1,lease_expires_at=?,updated_at=? WHERE id=? AND lease_token=? AND revision=?',
                (iso(now + timedelta(seconds=lease_seconds)), iso(now), task_id, lease_token, row['revision']))
            self._event('task_renewed', now, task_id, row['revision'] + 1)
            return self.db.one(f'SELECT * FROM {self.table("tasks")} WHERE id=?', (task_id,))

    @safe
    def finish(self, *, task_id, lease_token, now, succeeded=True, error_code=None):
        if type(succeeded) is not bool or (succeeded and error_code is not None) or (
                not succeeded and error_code not in (None, 'diagnostic_failed')):
            raise CentralControlError('invalid_task_result')
        with self.db.transaction():
            control = self._control(lock=True)
            row = self._leased(task_id, lease_token, now)
            if row['kind'] != 'diagnostic_snapshot':
                raise CentralControlError('invalid_task_result')
            result = {'kind': 'diagnostic_snapshot', 'scope': 'central_control_only', 'database': 'ok',
                      'publication_revision': control['revision'], 'desired_paused': bool(control['desired_paused']),
                      'external_calls': 0} if succeeded else None
            self.db.execute(f'UPDATE {self.table("tasks")} '
                'SET status=?,revision=revision+1,lease_token=NULL,lease_expires_at=NULL,updated_at=?,error_code=?,result_json=? '
                'WHERE id=? AND lease_token=? AND revision=?',
                ('succeeded' if succeeded else 'failed', iso(now), None if succeeded else 'diagnostic_failed',
                 encoded(result) if result else None, task_id, lease_token, row['revision']))
            self._event('task_succeeded' if succeeded else 'task_failed', now, task_id, row['revision'] + 1)
            return self.task(task_id)

    def _heartbeat_locked(self, module, status, now, error_code, details=None):
        previous = self.db.one(f'SELECT status,error_code,details_json FROM {self.table("modules")} WHERE module=?', (module,))
        raw = encoded(details) if details is not None else (previous['details_json'] if previous else '{}')
        self.db.execute(f'INSERT INTO {self.table("modules")}(module,observed_at,status,error_code,details_json) '
            'VALUES(?,?,?,?,?) ON CONFLICT(module) DO UPDATE SET observed_at=excluded.observed_at,'
            'status=excluded.status,error_code=excluded.error_code,details_json=excluded.details_json',
            (module, iso(now), status, error_code, raw))
        if not previous or previous['status'] != status or previous['error_code'] != error_code or previous['details_json'] != raw:
            self._event('module_observed', now)

    @safe
    def heartbeat(self, *, module, status, now, error_code=None, details=None):
        if module not in MODULES:
            raise CentralControlError('invalid_module')
        if (status not in ('ok', 'error') or status == 'ok' and error_code is not None
                or status == 'error' and error_code not in TASK_ERRORS):
            raise CentralControlError('invalid_heartbeat')
        try:
            if details is not None:
                details = safe_json(details, limit=4096)
                if not isinstance(details, dict):
                    raise ConfigError('invalid_configuration')
        except ConfigError:
            raise CentralControlError('invalid_heartbeat') from None
        with self.db.transaction():
            self._control(lock=True)
            self._heartbeat_locked(module, status, now, error_code, details)

    @safe
    def events(self, *, after=0, limit=50):
        bounded(after, 2_147_483_647, 'invalid_cursor', 0)
        bounded(limit, 100, 'invalid_limit')
        rows = self.db.rows(f'SELECT seq,code,target_id,revision,created_at FROM {self.table("events")} '
                            'WHERE seq>? ORDER BY seq LIMIT ?', (after, limit + 1))
        return {'events': rows[:limit], 'next_cursor': rows[min(len(rows), limit) - 1]['seq'] if rows else after,
                'has_more': len(rows) > limit}

    def _audit(self, operation_id, actor, kind, now, target_id=None):
        actor_identity(actor)
        self.db.execute(f'INSERT INTO {self.table("audit")}'
            '(operation_id,actor,kind,target_id,created_at) VALUES(?,?,?,?,?)',
            (operation_id, actor, kind, target_id, iso(now)))

    @safe
    def audit(self, *, limit=50):
        bounded(limit, 100, 'invalid_limit')
        return self.db.rows(f'SELECT operation_id,actor,kind,target_id,created_at FROM {self.table("audit")} '
                            'ORDER BY created_at DESC,operation_id DESC LIMIT ?', (limit,))

    @safe
    def switches(self, now):
        stored = {item['module']: item for item in self.db.rows(f'SELECT * FROM {self.table("switches")}')}
        result = []
        for module in ('global', *MODULES):
            row = stored.get(module, {'module': module, 'revision': 1, 'desired_paused': 0,
                'updated_at': '1970-01-01T00:00:00.000Z', 'observed_revision': None,
                'observed_paused': None, 'observed_at': None})
            item = dict(row)
            item['desired_paused'] = bool(item['desired_paused'])
            item['observed_paused'] = None if item['observed_paused'] is None else bool(item['observed_paused'])
            stamp = parse_date(item['observed_at']) if item['observed_at'] else None
            item['status'] = 'pending'
            if item['observed_revision'] == item['revision'] and stamp:
                item['status'] = 'observed' if timedelta(seconds=-5) <= now - stamp <= timedelta(seconds=90) else 'stale'
            result.append(item)
        return result

    @safe
    def set_switch(self, *, module, paused, expected_revision, operation_id, now, actor='owner:legacy'):
        identity(operation_id)
        actor_identity(actor)
        revision(expected_revision)
        if module not in ('global', *MODULES):
            raise CentralControlError('invalid_module')
        if type(paused) is not bool:
            raise CentralControlError('invalid_publication_state')
        kind = 'set_switch'
        value_hash = request_hash({'kind': kind, 'module': module, 'paused': paused,
            'expected_revision': expected_revision, 'actor': actor})
        with self.db.transaction():
            self._control(lock=True)
            if existing := self._operation(operation_id, kind, value_hash):
                return existing
            row = self.db.one(f'SELECT * FROM {self.table("switches")} WHERE module=?', (module,))
            if (row['revision'] if row else 1) != expected_revision:
                raise CentralControlError('revision_conflict')
            self.db.execute(f'INSERT INTO {self.table("switches")}'
                '(module,revision,desired_paused,updated_at) VALUES(?,?,?,?) '
                'ON CONFLICT(module) DO UPDATE SET revision=excluded.revision,'
                'desired_paused=excluded.desired_paused,updated_at=excluded.updated_at',
                (module, expected_revision + 1, int(paused), iso(now)))
            result = {'operation_id': operation_id, 'kind': kind, 'accepted': True,
                'module': module, 'desired': {'revision': expected_revision + 1, 'paused': paused}}
            self._event('switch_requested', now, module, expected_revision + 1)
            self._remember(operation_id, kind, value_hash, result, now)
            self._audit(operation_id, actor, kind, now, module)
        return result

    @safe
    def side_effect_guard(self, *, module, action, now, config_version=None):
        """Read current durable authority immediately before an external action.

        This authorizes a new request; it cannot recall an HTTP request already
        accepted remotely. No database transaction is held over the request.
        """
        if module not in MODULES:
            raise CentralControlError('invalid_module')
        if action not in ('collect', 'generate', 'publish'):
            raise CentralControlError('invalid_action')
        if config_version is not None:
            revision(config_version)
        with self.db.transaction():
            control = self._control(lock=True)
            allowed = self._switch_guard_locked(module, now)
            if action == 'publish':
                allowed = allowed and not control['desired_paused']
            if config_version is not None or action == 'publish':
                configuration = self.db.one(f'SELECT desired_version,applied_version FROM {self.table("config")} WHERE id=1')
                allowed = allowed and configuration is not None and configuration['desired_version'] == configuration['applied_version']
                if config_version is not None:
                    allowed = allowed and configuration['applied_version'] == config_version
            self._heartbeat_locked(module, 'ok', now, None)
            return bool(allowed)

    def _switch_guard_locked(self, module, now):
        rows = self.db.rows(f'SELECT * FROM {self.table("switches")} WHERE module IN (?,?)', ('global', module))
        global_state = next((row for row in rows if row['module'] == 'global'), None)
        allowed = global_state is not None and all(not row['desired_paused'] for row in rows)
        for row in rows:
            self.db.execute(f'UPDATE {self.table("switches")} SET observed_revision=revision,'
                'observed_paused=desired_paused,observed_at=? WHERE module=?', (iso(now), row['module']))
            if row['observed_revision'] != row['revision'] or row['observed_paused'] != row['desired_paused']:
                self._event('switch_observed', now, row['module'], row['revision'])
        return bool(allowed)

    @safe
    def config_state(self):
        row = self.db.one(f'SELECT * FROM {self.table("config")} WHERE id=1')
        if not row:
            raise CentralControlError('central_configuration_invalid')
        try:
            desired = validate_config(json.loads(row['desired_json']))
            applied = validate_config(json.loads(row['applied_json'])) if row['applied_json'] else None
        except (ValueError, ConfigError):
            raise CentralControlError('central_configuration_invalid') from None
        for version, value in ((row['desired_version'], desired), (row['applied_version'], applied)):
            if version:
                try:
                    if self._config_version(version, current=row)['value'] != value:
                        raise ValueError
                except (ValueError, CentralControlError):
                    raise CentralControlError('central_configuration_invalid') from None
        return {'desired_version': row['desired_version'], 'applied_version': row['applied_version'],
            'desired': desired, 'applied': applied, 'updated_at': row['updated_at'],
            'applied_at': row['applied_at'],
            'status': 'applied' if row['desired_version'] == row['applied_version'] else 'pending'}

    def _config_version(self, version, *, current=None):
        row = self.db.one(f'SELECT h.*,o.kind AS operation_kind,o.request_hash,'
            'o.response_json,o.created_at AS operation_at,a.actor AS audit_actor,'
            'a.kind AS audit_kind,a.created_at AS audit_at '
            f'FROM {self.table("config_versions")} h '
            f'LEFT JOIN {self.table("operations")} o ON o.id=h.operation_id '
            f'LEFT JOIN {self.table("audit")} a ON a.operation_id=h.operation_id WHERE h.version=?', (version,))
        if not row:
            raise CentralControlError('config_version_not_found')
        return self._config_snapshot(row, current=current)

    def _config_snapshot(self, row, *, current=None):
        """Immutable rows still fail closed on malformed data or broken provenance."""
        try:
            version = revision(row['version'])
            actor_identity(row['actor'])
            if not parse_date(row['created_at']):
                raise ValueError
            raw = json.loads(row['config_json'])
            value = validate_config(raw)
            restored = row['restored_from']
            if restored is not None:
                revision(restored)
                if restored >= version or not self.db.one(
                        f'SELECT version FROM {self.table("config_versions")} WHERE version=?', (restored,)):
                    raise ValueError
            if row['operation_id'] is None:
                if row['actor'] != 'system:bootstrap' or restored is not None:
                    raise ValueError
            else:
                identity(row['operation_id'])
                expected = {'operation_id': row['operation_id'], 'kind': 'set_config', 'accepted': True,
                            'desired_version': version, 'status': 'pending'}
                payload = {'kind': 'set_config', 'value': raw, 'expected_version': version - 1,
                           'actor': row['actor']}
                if restored is not None:
                    payload['restored_from'] = restored
                # Preserve stored number spelling when validating another language's
                # canonical JSON (e.g. Python 1.0 versus JavaScript 1).
                raw_envelope = encoded({**payload, 'value': None}).replace(
                    '"value":null', '"value":' + row['config_json'])
                hashes = (request_hash(payload), hashlib.sha256(raw_envelope.encode()).hexdigest())
                legacy_value = json.loads(encoded(value))
                if 'postbox' not in raw:
                    legacy_value.pop('postbox')
                if 'publication_scope' not in raw.get('automation', {}):
                    legacy_value['automation'].pop('publication_scope')
                compatible = raw == legacy_value
                if (version < 2 or not compatible or row['operation_kind'] != 'set_config'
                        or row['audit_kind'] != 'set_config' or row['audit_actor'] != row['actor']
                        or row['operation_at'] != row['created_at'] or row['audit_at'] != row['created_at']
                        or json.loads(row['response_json']) != expected or row['request_hash'] not in hashes):
                    raise ValueError
            current = current or self.db.one(f'SELECT * FROM {self.table("config")} WHERE id=1')
            if not current:
                raise ValueError
            for prefix in ('desired', 'applied'):
                if current[prefix + '_version'] == version:
                    if validate_config(json.loads(current[prefix + '_json'])) != value:
                        raise ValueError
            return {key: row[key] for key in ('version', 'created_at', 'actor', 'operation_id', 'restored_from')} | {'value': value}
        except (ValueError, TypeError, KeyError, ConfigError, CentralControlError):
            raise CentralControlError('central_configuration_invalid') from None

    @safe
    def config_history(self, limit=20, before_version=None):
        bounded(limit, 50, 'invalid_limit')
        if before_version is not None:
            revision(before_version)
        rows = self.db.rows(f'SELECT version FROM {self.table("config_versions")}'
            + (' WHERE version<?' if before_version is not None else '')
            + ' ORDER BY version DESC LIMIT ?',
            ((before_version,) if before_version is not None else ()) + (limit + 1,))
        items = [{key: value for key, value in self._config_version(row['version']).items() if key != 'value'}
                 for row in rows[:limit]]
        more = len(rows) > limit
        return {'items': items, 'has_more': more,
                'next_before_version': items[-1]['version'] if more else None}

    @safe
    def config_version(self, version):
        revision(version)
        return self._config_version(version)

    def _set_config(self, *, value, expected_version, operation_id, now, actor, restored_from=None):
        identity(operation_id)
        actor_identity(actor)
        revision(expected_version)
        try:
            value = validate_config(value)
        except ConfigError as error:
            raise CentralControlError(str(error)) from None
        kind = 'set_config'
        payload = {'kind': kind, 'value': value, 'expected_version': expected_version, 'actor': actor}
        if restored_from is not None:
            payload['restored_from'] = restored_from
        value_hash = request_hash(payload)
        if expected_version == 2_147_483_647:
            raise CentralControlError('invalid_revision')
        try:
            existing = self._operation(operation_id, kind, value_hash)
        except CentralControlError as error:
            if error.code != 'idempotency_conflict' or restored_from is None:
                raise
            # A restore can cross Python/JS number spelling (1.0 versus 1).
            # Permit only the same immutable, fully validated restore intent;
            # ordinary set_config and unrelated operations retain exact hashes.
            previous = self.db.one(f'SELECT operation_id,actor,restored_from '
                f'FROM {self.table("config_versions")} WHERE version=?', (expected_version + 1,))
            if (not previous or previous['operation_id'] != operation_id or previous['actor'] != actor
                    or previous['restored_from'] != restored_from):
                raise
            snapshot = self._config_version(expected_version + 1)
            if snapshot['value'] != value:
                raise
            return {'operation_id': operation_id, 'kind': kind, 'accepted': True,
                    'desired_version': expected_version + 1, 'status': 'pending'}
        if existing:
            return existing
        row = self.db.one(f'SELECT * FROM {self.table("config")} WHERE id=1')
        if not row or row['desired_version'] != expected_version:
            raise CentralControlError('revision_conflict')
        try:
            self._config_version(expected_version, current=row)
        except CentralControlError:
            raise CentralControlError('central_configuration_invalid') from None
        self.db.execute(f'UPDATE {self.table("config")} SET desired_version=desired_version+1,'
            'desired_json=?,updated_at=? WHERE id=1 AND desired_version=?',
            (encoded(value), iso(now), expected_version))
        result = {'operation_id': operation_id, 'kind': kind, 'accepted': True,
                  'desired_version': expected_version + 1, 'status': 'pending'}
        self._event('config_requested', now, revision_value=expected_version + 1)
        self._remember(operation_id, kind, value_hash, result, now)
        self._audit(operation_id, actor, kind, now)
        self.db.execute(f'INSERT INTO {self.table("config_versions")}'
            '(version,config_json,created_at,actor,operation_id,restored_from) VALUES(?,?,?,?,?,?)',
            (expected_version + 1, encoded(value), iso(now), actor, operation_id, restored_from))
        return result

    @safe
    def set_config(self, *, value, expected_version, operation_id, now, actor='owner:legacy'):
        with self.db.transaction():
            self._control(lock=True)
            return self._set_config(value=value, expected_version=expected_version, operation_id=operation_id,
                                    now=now, actor=actor)

    @safe
    def restore_config(self, *, version, expected_version, operation_id, now, actor='owner:legacy'):
        revision(version)
        with self.db.transaction():
            self._control(lock=True)
            value = self._config_version(version)['value']
            return self._set_config(value=value, expected_version=expected_version, operation_id=operation_id,
                                    now=now, actor=actor, restored_from=version)

    @safe
    def apply_config(self, *, version, now):
        """Worker calls only after validation and atomic local snapshot readback."""
        revision(version)
        with self.db.transaction():
            self._control(lock=True)
            row = self.db.one(f'SELECT * FROM {self.table("config")} WHERE id=1')
            if not row or row['desired_version'] != version:
                raise CentralControlError('revision_conflict')
            try:
                self._config_version(version, current=row)
            except CentralControlError:
                raise CentralControlError('central_configuration_invalid') from None
            self.db.execute(f'UPDATE {self.table("config")} SET applied_version=?,applied_json=desired_json,'
                            'applied_at=? WHERE id=1 AND desired_version=?', (version, iso(now), version))
            self._event('config_applied', now, revision_value=version)
            self._heartbeat_locked('configuration', 'ok', now, None)
        return self.config_state()

    @safe
    def enqueue_task(self, *, kind, payload, operation_id, now, actor='owner:legacy',
                     config_version=None, max_attempts=3):
        identity(operation_id)
        actor_identity(actor)
        if kind not in TASK_KINDS:
            raise CentralControlError('invalid_task_kind')
        bounded(max_attempts, 10, 'invalid_task_limit')
        if config_version is not None:
            revision(config_version)
        try:
            payload = safe_json(payload, limit=8192)
        except ConfigError:
            raise CentralControlError('invalid_task_payload') from None
        if not isinstance(payload, dict) or set(payload) - {'platform', 'topic_id', 'draft_id', 'media_id',
                'post_id', 'version', 'module', 'action', 'backup_id', 'limit', 'query', 'mode', 'options',
                'expected_revision', 'source_id', 'account_id', 'dry_run', 'force', 'reason',
                'evidence_id', 'body', 'hashtags', 'claims', 'image_policy', 'media', 'config_hash',
                'source_ids', 'channel_id', 'content_hash', 'label', 'status', 'topic_ids',
                'remote_id', 'expected_fingerprint', 'expected_remote_fingerprint', 'due_at', 'patch',
                'request_id', 'publication_id', 'preflight_id', 'preflight_digest', 'candidate_sha'}:
            raise CentralControlError('invalid_task_payload')
        if kind == 'approve_draft':
            identity(payload.get('draft_id'))
            revision(payload.get('expected_revision'))
            if actor == 'system:planner' or any(not isinstance(payload.get(key), str)
                    or not re.fullmatch(r'[A-Za-z0-9_@.:-]{1,160}', payload[key])
                    for key in ('account_id', 'channel_id')):
                raise CentralControlError('invalid_task_payload')
        if kind == 'publish_now':
            if (max_attempts != 1 or config_version is None or set(payload) != {'post_id'}
                    or not isinstance(actor, str) or actor.startswith('system:')):
                raise CentralControlError('invalid_task_payload')
            identity(payload.get('post_id'))
        if kind == 'publish_studio':
            if (max_attempts != 1 or config_version is None or set(payload) != {'publication_id'}
                    or not re.fullmatch(r'studio:[a-f0-9]{64}', actor)):
                raise CentralControlError('invalid_task_payload')
            identity(payload.get('publication_id'))
        if kind in {'sync_postbox', 'approve_postbox', 'reject_postbox'}:
            if max_attempts != 1 or config_version is None:
                raise CentralControlError('invalid_task_payload')
            if kind == 'sync_postbox':
                if payload:
                    raise CentralControlError('invalid_task_payload')
            else:
                if set(payload) != {'post_id', 'expected_revision'} or actor == 'system:planner':
                    raise CentralControlError('invalid_task_payload')
                identity(payload.get('post_id'))
                revision(payload.get('expected_revision'))
        if kind == 'service_action' and (payload.get('module') not in ('central_worker', 'publisher', 'scheduler')
                or payload.get('action') not in ('start', 'stop', 'restart', 'status')):
            raise CentralControlError('invalid_task_payload')
        operation_kind = 'enqueue_task'
        value_hash = request_hash({'kind': kind, 'payload': payload, 'config_version': config_version,
            'max_attempts': max_attempts, 'actor': actor})
        with self.db.transaction():
            self._control(lock=True)
            if existing := self._operation(operation_id, operation_kind, value_hash):
                return existing
            task_id = str(uuid.uuid4())
            self.db.execute(f'INSERT INTO {self.table("tasks")}'
                '(id,kind,status,revision,attempt,created_at,updated_at,payload_json,actor,config_version,max_attempts,available_at) '
                "VALUES(?,?,'queued',1,0,?,?,?,?,?,?,?)", (task_id, kind, iso(now), iso(now), encoded(payload),
                    actor, config_version, max_attempts, iso(now)))
            result = {'operation_id': operation_id, 'kind': operation_kind, 'accepted': True, 'task_id': task_id}
            self._event('task_queued', now, task_id, 1)
            self._remember(operation_id, operation_kind, value_hash, result, now)
            self._audit(operation_id, actor, kind, now, task_id)
            if kind == 'approve_draft':
                self.db.execute(f'INSERT INTO {self.table("owner_approvals")}'
                    '(task_id,operation_id,draft_id,revision,actor,account_id,channel_id,created_at) '
                    'VALUES(?,?,?,?,?,?,?,?)', (task_id, operation_id, payload['draft_id'],
                    payload['expected_revision'], actor, payload['account_id'], payload['channel_id'], iso(now)))
        return result

    @safe
    def finish_result(self, *, task_id, lease_token, now, result=None, error_code=None,
                      retryable=False, retry_delay_seconds=30):
        if error_code is not None and error_code not in TASK_ERRORS:
            raise CentralControlError('invalid_task_result')
        if type(retryable) is not bool:
            raise CentralControlError('invalid_task_result')
        bounded(retry_delay_seconds, 3600, 'invalid_limit', 1)
        try:
            result = safe_json({} if result is None else result, limit=8192)
        except ConfigError:
            raise CentralControlError('invalid_task_result') from None
        if not isinstance(result, dict) or error_code and result:
            raise CentralControlError('invalid_task_result')
        with self.db.transaction():
            self._control(lock=True)
            row = self._leased(task_id, lease_token, now)
            studio_deferred = row['kind'] == 'publish_studio' and result.get('status') == 'deferred' and not error_code
            if studio_deferred:
                from .studio_publishing import can_defer
                retry_delay_seconds = result.get('retry_after_seconds')
                bounded(retry_delay_seconds, 3600, 'invalid_limit', 60)
                if row['cancel_requested'] or not can_defer(self.db, {**row, 'payload': json.loads(row['payload_json'])}, now):
                    raise CentralControlError('invalid_task_result')
            if row['cancel_requested'] and error_code == 'lease_lost':
                error_code = 'external_result_unknown' if row['kind'] in EXTERNAL_TASKS else 'task_cancelled'
            if studio_deferred:
                status = 'queued'
            elif error_code == 'external_result_unknown':
                status = 'uncertain'
            elif error_code == 'task_cancelled':
                status = 'cancelled'
            elif error_code and retryable and row['attempt'] < row['max_attempts']:
                status = 'queued'
            else:
                status = 'failed' if error_code else 'succeeded'
            final_error = error_code if status in ('failed', 'uncertain', 'cancelled') else None
            self.db.execute(f'UPDATE {self.table("tasks")} SET status=?,revision=revision+1,'
                'lease_token=NULL,lease_expires_at=NULL,updated_at=?,error_code=?,result_json=?,available_at=? '
                'WHERE id=? AND lease_token=? AND revision=?', (status, iso(now), final_error,
                encoded(result) if status == 'succeeded' else None,
                iso(now + timedelta(seconds=retry_delay_seconds)) if status == 'queued' else iso(now),
                task_id, lease_token, row['revision']))
            code = 'task_retry' if status == 'queued' else 'task_' + status
            self._event(code, now, task_id, row['revision'] + 1)
            if row['kind'] == 'publish_studio':
                from .studio_publishing import task_receipt
                task_receipt(self.db, row, status, result, final_error, now)
        return self.task(task_id)

    @safe
    def reserve_budget(self, *, reservation_id, provider, amount_micros, limit_micros, period,
                       now, task_id=None):
        identity(reservation_id)
        if task_id is not None:
            identity(task_id)
        if provider not in ('tikhub', 'gemini_text', 'gemini_image', 'buffer') or not re.fullmatch(r'\d{4}-\d{2}(?:-\d{2})?', period or ''):
            raise CentralControlError('invalid_budget')
        bounded(amount_micros, 1_000_000_000_000, 'invalid_budget', 0)
        bounded(limit_micros, 1_000_000_000_000, 'invalid_budget', 0)
        with self.db.transaction():
            self._control(lock=True)
            previous = self.db.one(f'SELECT * FROM {self.table("budget")} WHERE id=?', (reservation_id,))
            if previous:
                if any(previous[key] != value for key, value in (('provider', provider), ('amount_micros', amount_micros),
                                                               ('period', period), ('task_id', task_id))):
                    raise CentralControlError('reservation_conflict')
                return previous
            total = self.db.one(f'SELECT COALESCE(SUM(CASE WHEN state=\'settled\' THEN actual_micros '
                f'ELSE amount_micros END),0) AS spent FROM {self.table("budget")} WHERE period=?', (period,))['spent']
            if total + amount_micros > limit_micros:
                raise CentralControlError('budget_exceeded')
            self.db.execute(f'INSERT INTO {self.table("budget")}'
                '(id,provider,period,amount_micros,state,task_id,created_at,updated_at) '
                "VALUES(?,?,?,?,'reserved',?,?,?)", (reservation_id, provider, period, amount_micros,
                task_id, iso(now), iso(now)))
            self._event('budget_reserved', now, reservation_id)
        return self.db.one(f'SELECT * FROM {self.table("budget")} WHERE id=?', (reservation_id,))

    @safe
    def settle_budget(self, *, reservation_id, actual_micros, now, uncertain=False):
        identity(reservation_id)
        if type(uncertain) is not bool:
            raise CentralControlError('invalid_budget')
        if uncertain:
            if actual_micros is not None:
                raise CentralControlError('invalid_budget')
        else:
            bounded(actual_micros, 1_000_000_000_000, 'invalid_budget', 0)
        with self.db.transaction():
            self._control(lock=True)
            row = self.db.one(f'SELECT * FROM {self.table("budget")} WHERE id=?', (reservation_id,))
            if not row:
                raise CentralControlError('reservation_not_found')
            state = 'uncertain' if uncertain else 'settled'
            if row['state'] == 'settled':
                if state != 'settled' or row['actual_micros'] != actual_micros:
                    raise CentralControlError('reservation_conflict')
                return row
            self.db.execute(f'UPDATE {self.table("budget")} SET actual_micros=?,state=?,updated_at=? WHERE id=?',
                (actual_micros, state, iso(now), reservation_id))
            self._event('budget_settled', now, reservation_id)
        return self.db.one(f'SELECT * FROM {self.table("budget")} WHERE id=?', (reservation_id,))

    @safe
    def budget_state(self):
        rows = self.db.rows(f'SELECT period,provider,state,COUNT(*) AS count,SUM(amount_micros) AS reserved_micros,'
            f'SUM(actual_micros) AS actual_micros FROM {self.table("budget")} '
            'GROUP BY period,provider,state ORDER BY period DESC,provider,state LIMIT 100')
        # PostgreSQL SUM(bigint) returns Decimal; transport uses exact integer
        # microdollars, preserving unknown actual cost as null (never zero).
        return [{**row, **{key: None if row[key] is None else int(row[key])
                          for key in ('count', 'reserved_micros', 'actual_micros')}} for row in rows]

    @safe
    def reserve_call_budget(self, *, reservation_id, provider, amount_micros,
                            daily_limit_micros, monthly_limit_micros, now, task_id=None):
        """Reserve both windows atomically; no orphan day reservation on month denial."""
        identity(reservation_id)
        if task_id is not None:
            identity(task_id)
        if provider not in ('tikhub', 'gemini_text', 'gemini_image', 'buffer'):
            raise CentralControlError('invalid_budget')
        for value in (amount_micros, daily_limit_micros, monthly_limit_micros):
            bounded(value, 1_000_000_000_000, 'invalid_budget', 0)
        day = now.astimezone(UTC).strftime('%Y-%m-%d')
        month = day[:7]
        daily_id = str(uuid.uuid5(uuid.UUID(reservation_id), 'day:' + day))
        monthly_id = str(uuid.uuid5(uuid.UUID(reservation_id), 'month:' + month))
        entries = ((daily_id, day, daily_limit_micros), (monthly_id, month, monthly_limit_micros))
        existing_rows = []
        with self.db.transaction():
            self._control(lock=True)
            for budget_id, period, limit in entries:
                previous = self.db.one(f'SELECT * FROM {self.table("budget")} WHERE id=?', (budget_id,))
                existing_rows.append(previous)
                if previous:
                    if any(previous[key] != value for key, value in (('provider', provider),
                            ('amount_micros', amount_micros), ('period', period), ('task_id', task_id))):
                        raise CentralControlError('reservation_conflict')
                    continue
                total = self.db.one(f'SELECT COALESCE(SUM(CASE WHEN state=\'settled\' THEN actual_micros '
                    f'ELSE amount_micros END),0) AS spent FROM {self.table("budget")} WHERE period=?', (period,))['spent']
                if total + amount_micros > limit:
                    raise CentralControlError('budget_exceeded')
            # A complete call reservation always has both periods. A partial
            # historical reservation must be reconciled instead of reused.
            if any(existing_rows) and not all(existing_rows):
                raise CentralControlError('reservation_conflict')
            for budget_id, period, _ in entries:
                if all(existing_rows):
                    break
                self.db.execute(f'INSERT INTO {self.table("budget")}'
                    '(id,provider,period,amount_micros,state,task_id,created_at,updated_at) '
                    "VALUES(?,?,?,?,'reserved',?,?,?)", (budget_id, provider, period, amount_micros,
                    task_id, iso(now), iso(now)))
                self._event('budget_reserved', now, budget_id)
        return {'daily_id': daily_id, 'monthly_id': monthly_id, 'reserved_new': not any(existing_rows),
                'amount_micros': amount_micros, 'provider': provider,
                'daily': self.db.one(f'SELECT * FROM {self.table("budget")} WHERE id=?', (daily_id,)),
                'monthly': self.db.one(f'SELECT * FROM {self.table("budget")} WHERE id=?', (monthly_id,))}
