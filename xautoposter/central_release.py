"""Owner-authorized code releases using the installed, immutable host controller.

No production action is enabled by importing this module. The independent root
manager must provide a read-only GitHub client, live observations, an owner-proof
loader and an installed-controller runner. Preflights expire, bind exact versions
and are consumed once. An interrupted action is inspected, never replayed.

The observer is a trust boundary: it reads the real pointer, effective launcher,
systemd, database pause/fence and receipt lineage, rather than worker heartbeats.
Database restore, configuration replacement and publisher resume are deliberately
separate owner operations. This module never imports candidate code as root.
"""

import base64
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import uuid

from .security import local_file_lock

REPOSITORY = 'lesanderst2of-hash/x-'
API = '/repos/' + REPOSITORY
SHA = re.compile(r'[0-9a-f]{40}')
HASH = re.compile(r'[0-9a-f]{64}')
ACTOR = re.compile(r'[A-Za-z0-9@._:+-]{1,128}')
WORKFLOW_PATH = '.github/workflows/ci.yml'
# A changed workflow requires a separate review of the installed policy. Merely
# keeping four job names while replacing their tests cannot authorize a release.
WORKFLOW_HASH = 'f986368846433a8358a5be044d03d31f7dfda53293f3bd5bb5589246196bc3e9'
CONTROLLER_PATH = Path('/usr/local/lib/xautoposter-deploy/controller.py')
SETTINGS_PATH = Path('/etc/xautoposter-deploy/settings.json')
CONTROLLER_HASH = 'cddb56ccbc5cfabf52390f09903bcb3f38e5401f81df02202fc49172113e8edd'
TASK_KINDS = {'deploy': 'deploy_release', 'rollback': 'rollback_release'}
MANAGER_TASK_KINDS = frozenset({'service_action', 'backup', 'verify_backup', 'release_preflight', *TASK_KINDS.values()})
REQUIRED_STEPS = {
    'x-reader-offline': (
        "python -m unittest discover -s tests -p 'test_agent_reach_x.py' -v",
        "python -m unittest discover -s tests -p 'test_x_cli_tracking.py' -v",
        'python -m xautoposter x-reader-check',
    ),
    'cloud-console': (
        'NODE_PATH="$GITHUB_WORKSPACE/cloud-console/node_modules" node scripts/test_ui_dom.cjs',
        'npm test', 'Verify health Issue alert lifecycle offline', 'npm run build',
    ),
    'windows': (
        'python scripts/validate_project.py',
        'python -m unittest discover -s tests -v -f', 'python -m xautoposter demo',
    ),
    'test': (
        'python -m ruff check xautoposter scripts tests',
        'PYTHONPATH=. python scripts/validate_project.py',
        'python -m unittest discover -s tests -v', 'python -m xautoposter demo',
    ),
}
ERRORS = frozenset({
    'release_disabled', 'github_unavailable', 'candidate_not_main', 'ci_not_passed',
    'workflow_changed', 'invalid_release_payload', 'preflight_not_found', 'preflight_expired',
    'preflight_consumed', 'preflight_changed', 'owner_authorization_required', 'lease_lost',
    'handoff_required', 'baseline_changed', 'observation_unavailable', 'release_busy',
    'idempotency_conflict', 'protected_change', 'release_failed', 'release_result_unknown',
    'release_readback_failed', 'release_rolled_back', 'rollback_point_invalid',
    'history_changed', 'controller_unavailable',
})
HELPER_STATES = frozenset({
    'idle', 'debouncing', 'validating', 'waiting_for_worker', 'deployed', 'failed',
    'manual_review_required', 'rolled_back', 'rollback_failed', 'check_failed', 'blocked',
    'interrupted', 'superseded', 'duplicate_check_skipped',
})


class ReleaseError(ValueError):
    """Fixed error codes only; tokens, remote errors and commands never enter DTOs."""

    def __init__(self, code):
        self.code = code if code in ERRORS else 'release_failed'
        super().__init__(self.code)


def stamp(now):
    if not isinstance(now, datetime) or now.tzinfo is None:
        raise ReleaseError('invalid_release_payload')
    return now.astimezone(UTC).isoformat(timespec='microseconds')


def date(value):
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            raise ValueError
        return parsed.astimezone(UTC)
    except (AttributeError, TypeError, ValueError):
        raise ReleaseError('observation_unavailable') from None


def identifier(value):
    try:
        if not isinstance(value, str) or str(uuid.UUID(value)) != value:
            raise ValueError
    except (ValueError, AttributeError):
        raise ReleaseError('invalid_release_payload') from None
    return value


def integer(value, minimum=0):
    return type(value) is int and minimum <= value <= 2**63 - 1


def sha(value):
    return isinstance(value, str) and SHA.fullmatch(value) is not None


def hash_value(value):
    return isinstance(value, str) and HASH.fullmatch(value) is not None


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def value_hash(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def private_directory(path):
    path = Path(path)
    if path.is_symlink() or any(parent.is_symlink() for parent in path.parents):
        raise ReleaseError('release_disabled')
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    if (not path.is_dir() or path.stat().st_mode & 0o077
            or (hasattr(os, 'getuid') and path.stat().st_uid != os.getuid())):
        raise ReleaseError('release_disabled')
    return path


def read_json(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 200_000:
        raise ReleaseError('release_disabled')
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        raise ReleaseError('release_disabled') from None


def atomic_json(path, value):
    descriptor, temporary = tempfile.mkstemp(prefix='.release-', dir=path.parent)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, 'w') as handle:
            handle.write(canonical(value) + '\n')
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        if hasattr(os, 'O_DIRECTORY'):
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GitHubReadClient:
    """GET-only, fixed repository, bounded JSON; no token appears in results.

    The optional token loader reads the already authorized private server secret.
    It is never supplied through a task payload. No Actions retry/cancel/write API
    exists here and a quota error remains a failed verification.
    """

    def __init__(self, token_loader=None, *, approved=False, opener=None):
        self.token_loader, self.approved = token_loader, approved
        self.opener = opener or build_opener(NoRedirect)

    def __call__(self, path):
        parsed = urlsplit(path)
        if (not self.approved or parsed.scheme or parsed.netloc or parsed.fragment
                or not path.startswith(API + '/') or re.search(r'[\x00-\x20\\]', path)):
            raise ReleaseError('github_unavailable')
        headers = {'Accept': 'application/vnd.github+json', 'User-Agent': 'x-central-release',
                   'X-GitHub-Api-Version': '2022-11-28', 'Cache-Control': 'no-cache'}
        try:
            token = self.token_loader() if self.token_loader else None
            if token is not None:
                if not isinstance(token, str) or not token or re.search(r'\s', token):
                    raise ReleaseError('github_unavailable')
                headers['Authorization'] = 'Bearer ' + token
            with self.opener.open(Request('https://api.github.com' + path, headers=headers, method='GET'),
                                  timeout=20) as response:
                raw = response.read(2_000_001)
                if len(raw) > 2_000_000:
                    raise ReleaseError('github_unavailable')
                value = json.loads(raw)
                if not isinstance(value, dict):
                    raise ReleaseError('github_unavailable')
                return value
        except ReleaseError:
            raise
        except (HTTPError, URLError, OSError, ValueError, TypeError):
            raise ReleaseError('github_unavailable') from None


def verify_ci(fetch, candidate_sha, *, action='deploy', workflow_hash=WORKFLOW_HASH):
    """Fresh main ancestry, pinned workflow, latest run/attempt and four real jobs.

    Job lists use the attempt-specific endpoint, so a green earlier attempt cannot
    hide a later cancelled or quota-blocked attempt. A PR run never proves that
    the merged main commit passed. No network request here can mutate GitHub.
    """
    if not callable(fetch) or not sha(candidate_sha) or action not in TASK_KINDS or workflow_hash != WORKFLOW_HASH:
        raise ReleaseError('github_unavailable')
    try:
        branch = fetch(API + '/branches/main')
        main_sha = branch['commit']['sha']
        if branch.get('name') != 'main' or not sha(main_sha):
            raise ReleaseError('github_unavailable')
        if action == 'deploy' and main_sha != candidate_sha:
            raise ReleaseError('candidate_not_main')
        if action == 'rollback' and main_sha != candidate_sha:
            comparison = fetch(API + '/compare/' + candidate_sha + '...' + main_sha)
            if (comparison.get('status') not in ('ahead', 'identical')
                    or comparison.get('merge_base_commit', {}).get('sha') != candidate_sha):
                raise ReleaseError('candidate_not_main')
        source = fetch(API + '/contents/' + WORKFLOW_PATH + '?ref=' + candidate_sha)
        if source.get('type') != 'file' or source.get('encoding') != 'base64' or source.get('path') != WORKFLOW_PATH:
            raise ReleaseError('workflow_changed')
        try:
            content = base64.b64decode(''.join(source['content'].split()), validate=True)
        except (ValueError, TypeError, KeyError):
            raise ReleaseError('workflow_changed') from None
        if len(content) > 50_000 or hashlib.sha256(content).hexdigest() != WORKFLOW_HASH:
            raise ReleaseError('workflow_changed')
        workflow = fetch(API + '/actions/workflows/ci.yml')
        if (not integer(workflow.get('id'), 1) or workflow.get('path') != WORKFLOW_PATH
                or workflow.get('state') != 'active'):
            raise ReleaseError('ci_not_passed')
        query = urlencode({'branch': 'main', 'event': 'push', 'head_sha': candidate_sha, 'per_page': 100})
        listing = fetch(API + '/actions/workflows/ci.yml/runs?' + query)
        runs = listing.get('workflow_runs')
        if (not isinstance(runs, list) or not runs or not integer(listing.get('total_count'), 1)
                or listing['total_count'] != len(runs) or len(runs) > 100):
            raise ReleaseError('ci_not_passed')
        # Do not search backwards for an old green run after a newer failure.
        if any(not isinstance(run, dict) or not integer(run.get('id'), 1) for run in runs):
            raise ReleaseError('ci_not_passed')
        selected = max(runs, key=lambda run: run['id'])
        run = fetch(API + '/actions/runs/' + str(selected['id']))
        if (run.get('id') != selected['id'] or run.get('workflow_id') != workflow['id']
                or run.get('path') != WORKFLOW_PATH or run.get('head_sha') != candidate_sha
                or run.get('head_branch') != 'main' or run.get('event') != 'push'
                or run.get('head_repository', {}).get('full_name') != REPOSITORY
                or run.get('status') != 'completed' or run.get('conclusion') != 'success'
                or not integer(run.get('run_attempt'), 1)):
            raise ReleaseError('ci_not_passed')
        jobs_value = fetch(API + '/actions/runs/' + str(run['id']) + '/attempts/'
                           + str(run['run_attempt']) + '/jobs?per_page=100')
        jobs = jobs_value.get('jobs')
        if (not isinstance(jobs, list) or jobs_value.get('total_count') != len(REQUIRED_STEPS)
                or len(jobs) != len(REQUIRED_STEPS) or any(not isinstance(job, dict) for job in jobs)):
            raise ReleaseError('ci_not_passed')
        indexed = {job.get('name'): job for job in jobs}
        if set(indexed) != set(REQUIRED_STEPS):
            raise ReleaseError('ci_not_passed')
        evidence = []
        for name, required in REQUIRED_STEPS.items():
            job = indexed[name]
            steps = job.get('steps')
            if (not integer(job.get('id'), 1) or job.get('run_id') != run['id']
                    or job.get('head_sha') != candidate_sha or job.get('status') != 'completed'
                    or job.get('conclusion') != 'success' or not isinstance(steps, list) or not steps
                    or date(job.get('completed_at')) < date(job.get('started_at'))):
                raise ReleaseError('ci_not_passed')
            actual, numbers = set(), set()
            for step in steps:
                if (not isinstance(step, dict) or not integer(step.get('number'), 1)
                        or step['number'] in numbers or not isinstance(step.get('name'), str)
                        or step.get('status') != 'completed' or step.get('conclusion') not in ('success', 'skipped')):
                    raise ReleaseError('ci_not_passed')
                numbers.add(step['number'])
                if step['conclusion'] == 'success':
                    if date(step.get('completed_at')) < date(step.get('started_at')):
                        raise ReleaseError('ci_not_passed')
                    actual.add(step['name'].removeprefix('Run '))
            if not set(required).issubset(actual):
                raise ReleaseError('ci_not_passed')
            evidence.append({'name': name, 'id': job['id'], 'steps': len(steps),
                             'checks': list(required), 'completed_at': job['completed_at']})
        # A branch move during a long read invalidates this preflight immediately.
        if fetch(API + '/branches/main').get('commit', {}).get('sha') != main_sha:
            raise ReleaseError('candidate_not_main')
        result = {'candidate_sha': candidate_sha, 'main_sha': main_sha, 'workflow_hash': WORKFLOW_HASH,
                  'run_id': run['id'], 'run_attempt': run['run_attempt'], 'jobs': evidence}
        return result | {'digest': value_hash(result)}
    except ReleaseError as error:
        if error.code == 'observation_unavailable':
            raise ReleaseError('ci_not_passed') from None
        raise
    except (KeyError, TypeError, ValueError, AttributeError, OSError):
        raise ReleaseError('github_unavailable') from None


@dataclass(frozen=True)
class ReleasePolicy:
    enabled: bool = False
    github_read_approved: bool = False
    execution_enabled: bool = False
    ttl_seconds: int = 180

    def validate(self):
        if (any(type(flag) is not bool for flag in (self.enabled, self.github_read_approved, self.execution_enabled))
                or not integer(self.ttl_seconds, 1) or self.ttl_seconds > 300):
            raise ReleaseError('release_disabled')


OBSERVATION_BOOL = (
    'global_paused', 'publication_paused', 'legacy_timer_active', 'legacy_timer_enabled',
    'legacy_worker_active', 'publisher_active', 'business_active', 'launcher_verified', 'transition_pending',
    'deployment_held', 'rollback_verified', 'schema_compatible',
)
OBSERVATION_INT = (
    'config_version', 'applied_config_version', 'global_revision', 'publication_revision',
    'ownership_epoch', 'active_publishers', 'unresolved_submissions', 'receipt_watermark',
)
BASELINE_FIELDS = (
    'online_sha', 'runtime_sha', 'config_hash', 'central_config_hash', 'config_version',
    'applied_config_version', 'global_revision', 'publication_revision', 'ownership_epoch',
    'publication_owner', 'rollback_sha', 'history_id',
)


def observation(value, now):
    if not isinstance(value, dict):
        raise ReleaseError('observation_unavailable')
    if (any(type(value.get(field)) is not bool for field in OBSERVATION_BOOL)
            or any(not integer(value.get(field)) for field in OBSERVATION_INT)
            or not all(sha(value.get(field)) for field in ('online_sha', 'runtime_sha', 'rollback_sha'))
            or not all(hash_value(value.get(field)) for field in ('config_hash', 'central_config_hash'))
            or value.get('publication_owner') not in ('central', 'legacy', 'unknown')
            or not isinstance(value.get('history_id'), str) or not ACTOR.fullmatch(value['history_id'])
            or not -5 <= (now - date(value.get('observed_at'))).total_seconds() <= 15):
        raise ReleaseError('observation_unavailable')
    fields = set(OBSERVATION_BOOL + OBSERVATION_INT + BASELINE_FIELDS + ('observed_at',))
    return {field: value[field] for field in sorted(fields)}


def handoff_safe(value):
    return (value['global_paused'] and value['publication_paused']
            and not any(value[field] for field in ('legacy_timer_active', 'legacy_timer_enabled',
                'legacy_worker_active', 'publisher_active', 'business_active', 'transition_pending', 'deployment_held'))
            and value['active_publishers'] == 0 and value['unresolved_submissions'] == 0
            and value['launcher_verified'] and value['schema_compatible']
            and value['publication_owner'] == 'central'
            and value['config_version'] == value['applied_config_version'])


def manager_kinds(kinds):
    if kinds is None:
        return sorted(MANAGER_TASK_KINDS)
    if (not isinstance(kinds, (tuple, list, set, frozenset)) or not kinds
            or any(kind not in MANAGER_TASK_KINDS for kind in kinds)):
        raise ReleaseError('owner_authorization_required')
    return sorted(set(kinds))


def load_authority(db, task_id, *, kinds=None):
    """Only the manager's own restricted DB login calls this read-only loader.

    Worker UPDATE cannot change task kind/actor/payload/config/max_attempts and
    worker INSERT is limited to planner kinds. Neither application role can
    UPDATE/DELETE the operation or audit rows. Their join is the immutable owner
    proof; a socket request's owner_authorized flag is never evidence.
    """
    identifier(task_id)
    allowed = manager_kinds(kinds)
    prefix = 'xcontrol.' if db.pg else ''
    placeholders = ','.join('?' for _ in allowed)
    row = db.one('SELECT t.id AS task_id,t.kind AS task_kind,t.status AS task_status,'
        't.actor AS task_actor,t.payload_json AS task_payload_json,t.cancel_requested,'
        't.lease_expires_at,t.config_version,t.max_attempts,t.created_at AS task_created_at,'
        'o.id AS operation_id,o.kind AS operation_kind,o.request_hash AS operation_request_hash,'
        'o.response_json AS operation_response_json,o.created_at AS operation_created_at,'
        'a.actor AS audit_actor,a.kind AS audit_kind,a.target_id AS audit_target_id,'
        'a.created_at AS audit_created_at '
        f'FROM {prefix}central_tasks t JOIN {prefix}central_audit a ON a.target_id=t.id '
        f'JOIN {prefix}central_operations o ON o.id=a.operation_id '
        f'WHERE t.id=? AND t.kind IN ({placeholders})', (task_id, *allowed))
    return dict(row) if row else None


def verify_authority(value, task_id, payload, now, *, kinds=None, actor=None):
    """Validate the independent raw DB proof, returning a normalized private DTO.

    Shared by service/backup and release executors. The manager has SELECT-only
    privileges; the worker cannot supply this dictionary over its Unix socket.
    """
    allowed = manager_kinds(kinds)
    if (not isinstance(value, dict) or value.get('task_id') != task_id
            or value.get('task_kind') not in allowed
            or not isinstance(value.get('task_actor'), str) or not ACTOR.fullmatch(value['task_actor'])
            or value['task_actor'].startswith('system:')
            or (actor is not None and value['task_actor'] != actor)
            or value.get('audit_actor') != value['task_actor']
            or value.get('audit_kind') not in (value['task_kind'], 'enqueue_task')
            or value.get('audit_target_id') != task_id
            or value.get('operation_kind') != 'enqueue_task' or type(value.get('max_attempts')) is not int
            or value['max_attempts'] != 1
            or (value.get('config_version') is not None and not integer(value['config_version'], 1))):
        raise ReleaseError('owner_authorization_required')
    try:
        identifier(value.get('operation_id'))
        stored_payload = json.loads(value['task_payload_json'])
        response = json.loads(value['operation_response_json'])
        expected_hash = value_hash({'kind': value['task_kind'], 'payload': stored_payload,
            'config_version': value['config_version'], 'max_attempts': value['max_attempts'],
            'actor': value['task_actor']})
        if (stored_payload != payload or not isinstance(stored_payload, dict)
                or not hash_value(value.get('operation_request_hash'))
                or value['operation_request_hash'] != expected_hash
                or response != {'operation_id': value['operation_id'], 'kind': 'enqueue_task',
                                'accepted': True, 'task_id': task_id}
                or date(value['task_created_at']) != date(value['operation_created_at'])
                or date(value['task_created_at']) != date(value['audit_created_at'])
                or date(value['task_created_at']) > now + timedelta(seconds=5)):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise ReleaseError('owner_authorization_required') from None
    try:
        if (value.get('task_status') != 'running' or value.get('cancel_requested') not in (0, False)
                or date(value.get('lease_expires_at')) <= now):
            raise ValueError
    except (TypeError, ValueError):
        raise ReleaseError('lease_lost') from None
    return {'id': task_id, 'kind': value['task_kind'], 'actor': value['task_actor'],
            'payload': stored_payload, 'lease_until': value['lease_expires_at'],
            'operation_id': value['operation_id'], 'created_at': value['task_created_at']}


class ReleaseManager:
    """Private manager API; all four dependencies are trusted server-side objects.

    authority_loader(task_id) returns the raw joined task/operation/audit rows
    from load_authority using the manager's own restricted connection. The worker
    cannot supply an owner_authorized flag. verify_authority checks the immutable
    hashes/bindings and the current lease again at the actual pointer switch.
    """

    def __init__(self, *, state_dir, github_fetch=None, authority_loader=None, observe=None,
                 runner=None, policy=None, clock=None):
        self.state = private_directory(state_dir)
        self.preflights = private_directory(self.state / 'preflights')
        self.receipts = private_directory(self.state / 'receipts')
        self.fetch, self.authority, self.observe, self.runner = github_fetch, authority_loader, observe, runner
        self.policy = policy or ReleasePolicy()
        self.policy.validate()
        self.clock = clock or (lambda: datetime.now(UTC))

    def capabilities(self):
        disabled = {'deploy': False, 'rollback': False, 'protocol': 1, 'helper_digest': None}
        if (not self.policy.enabled or not self.policy.github_read_approved
                or not self.policy.execution_enabled or not callable(self.fetch)
                or not callable(self.authority) or not callable(self.observe) or self.runner is None):
            return disabled
        try:
            result = self.runner.capabilities()
            if (result.get('protocol') != 1 or not hash_value(result.get('helper_digest'))
                    or result.get('uses_original_controller') is not True):
                return disabled
            return {key: bool(result.get(key)) for key in ('deploy', 'rollback')} | {
                'protocol': 1, 'helper_digest': result['helper_digest']}
        except Exception:
            return disabled

    def preflight(self, *, action, candidate_sha, actor, now):
        if (action not in TASK_KINDS or not sha(candidate_sha) or not isinstance(actor, str)
                or not ACTOR.fullmatch(actor) or actor.startswith('system:')):
            raise ReleaseError('invalid_release_payload')
        stamp(now)
        blockers, baseline, ci = [], None, None
        capabilities = self.capabilities()
        if not capabilities[action]:
            blockers.append('release_disabled')
        if callable(self.observe):
            try:
                baseline = observation(self.observe(), now)
                if not handoff_safe(baseline) or baseline['runtime_sha'] != baseline['online_sha']:
                    blockers.append('handoff_required')
                if not baseline['rollback_verified']:
                    blockers.append('rollback_point_invalid')
                if action == 'rollback' and candidate_sha != baseline['rollback_sha']:
                    blockers.append('rollback_point_invalid')
                if candidate_sha == baseline['online_sha']:
                    blockers.append('baseline_changed')
            except ReleaseError as error:
                blockers.append(error.code)
            except Exception:
                blockers.append('observation_unavailable')
        else:
            blockers.append('observation_unavailable')
        if self.policy.enabled and self.policy.github_read_approved and callable(self.fetch):
            try:
                ci = verify_ci(self.fetch, candidate_sha, action=action)
            except ReleaseError as error:
                blockers.append(error.code)
        else:
            blockers.append('github_unavailable')
        result = {'version': 1, 'id': str(uuid.uuid4()), 'action': action, 'candidate_sha': candidate_sha,
                  'actor': actor, 'created_at': stamp(now),
                  'expires_at': stamp(now + timedelta(seconds=self.policy.ttl_seconds)),
                  'eligible': not blockers, 'blockers': sorted(set(blockers)), 'baseline': baseline,
                  'ci': ci, 'capabilities': capabilities, 'database_restore': False,
                  'resume_publisher': False, 'needs_reconcile_before_resume': True}
        result['digest'] = value_hash(result)
        atomic_json(self.preflights / (result['id'] + '.json'), result)
        return result

    def receipt(self, request_id):
        path = self.receipts / (identifier(request_id) + '.json')
        if not path.exists():
            raise ReleaseError('preflight_not_found')
        return read_json(path)

    def _authority(self, request_id, payload, preflight, now):
        try:
            value = self.authority(request_id) if callable(self.authority) else None
        except Exception:
            raise ReleaseError('owner_authorization_required') from None
        proof = verify_authority(value, request_id, payload, now,
                                 kinds=(TASK_KINDS[preflight['action']],), actor=preflight['actor'])
        if date(proof['created_at']) < date(preflight['created_at']):
            raise ReleaseError('owner_authorization_required')

    def _checkpoint(self, request_id, payload, preflight, now, *, stage='before_switch'):
        self._authority(request_id, payload, preflight, now)
        if now >= date(preflight['expires_at']) or now < date(preflight['created_at']) - timedelta(seconds=5):
            raise ReleaseError('preflight_expired')
        capabilities = self.capabilities()
        if capabilities != preflight['capabilities'] or not capabilities[preflight['action']]:
            raise ReleaseError('release_disabled')
        baseline = preflight['baseline']
        try:
            current = observation(self.observe(), now)
        except Exception:
            raise ReleaseError('observation_unavailable') from None
        # Only the installed controller, while holding its own deployment and
        # publication locks, calls after_intent for the transition it just wrote.
        # All other callers must see no pending transition at all.
        if stage not in ('before_switch', 'after_intent'):
            raise ReleaseError('invalid_release_payload')
        checked = current | {'transition_pending': False} if stage == 'after_intent' else current
        if not handoff_safe(checked):
            raise ReleaseError('handoff_required')
        if any(current[field] != baseline[field] for field in BASELINE_FIELDS):
            raise ReleaseError('baseline_changed')
        if current['receipt_watermark'] < baseline['receipt_watermark']:
            raise ReleaseError('history_changed')
        ci = verify_ci(self.fetch, preflight['candidate_sha'], action=preflight['action'])
        if ci['digest'] != preflight['ci']['digest']:
            raise ReleaseError('preflight_changed')
        return current

    def execute(self, *, request_id, payload, now):
        request_id = identifier(request_id)
        if (not isinstance(payload, dict) or set(payload) != {'preflight_id', 'preflight_digest', 'candidate_sha'}
                or not sha(payload.get('candidate_sha')) or not hash_value(payload.get('preflight_digest'))):
            raise ReleaseError('invalid_release_payload')
        identifier(payload.get('preflight_id'))
        request_hash = value_hash(payload)
        with local_file_lock(self.receipts / (request_id + '.lock')) as acquired:
            path = self.receipts / (request_id + '.json')
            if path.exists():
                previous = read_json(path)
                if previous.get('request_hash') != request_hash:
                    raise ReleaseError('idempotency_conflict')
                return previous
            if not acquired:
                return {'id': request_id, 'status': 'uncertain', 'error_code': 'release_result_unknown', 'result': None}
            result = {'id': request_id, 'request_hash': request_hash, 'status': 'uncertain',
                      'error_code': 'release_result_unknown', 'created_at': stamp(now), 'result': None}
            # The receipt exists before any external helper or pointer mutation.
            atomic_json(path, result)
            attempted = False
            try:
                preflight_path = self.preflights / (payload['preflight_id'] + '.json')
                if not preflight_path.exists():
                    raise ReleaseError('preflight_not_found')
                preflight = read_json(preflight_path)
                digest = preflight.get('digest')
                if (digest != payload['preflight_digest'] or digest != value_hash({key: value for key, value in preflight.items()
                        if key != 'digest'}) or preflight.get('version') != 1
                        or preflight.get('candidate_sha') != payload['candidate_sha']):
                    raise ReleaseError('preflight_changed')
                if not preflight.get('eligible'):
                    raise ReleaseError('release_disabled')
                with local_file_lock(self.preflights / (preflight['id'] + '.lock')) as held:
                    if not held:
                        raise ReleaseError('release_busy')
                    consumed = self.preflights / (preflight['id'] + '.consumed.json')
                    if consumed.exists():
                        raise ReleaseError('preflight_consumed')
                    self._checkpoint(request_id, payload, preflight, now)
                    atomic_json(consumed, {'request_id': request_id, 'at': stamp(now)})
                    spec = {key: preflight[key] for key in ('action', 'candidate_sha', 'baseline', 'ci')}
                    spec.update(request_id=request_id, preflight_id=preflight['id'])
                    attempted = True
                    helper = self.runner(spec, checkpoint=lambda stage='before_switch': self._checkpoint(
                        request_id, payload, preflight, self.clock(), stage=stage))
                    helper_state = helper.get('status') if isinstance(helper, dict) else None
                    if helper_state not in HELPER_STATES:
                        raise ReleaseError('release_result_unknown')
                    actual = observation(self.observe(), self.clock())
                    expected_state = 'deployed' if preflight['action'] == 'deploy' else 'rolled_back'
                    verified = self._readback(preflight, actual)
                    safe_result = {'action': preflight['action'], 'candidate_sha': preflight['candidate_sha'],
                                   'helper_state': helper_state, 'observed': actual,
                                   'deployed': helper_state == expected_state and verified,
                                   'database_restored': False, 'publisher_resumed': False,
                                   'needs_reconcile_before_resume': True}
                    result['result'] = safe_result
                    if helper_state == expected_state and verified:
                        result.update(status='succeeded', error_code=None)
                    elif helper_state == 'manual_review_required':
                        result.update(status='failed', error_code='protected_change')
                    elif helper_state in ('debouncing', 'waiting_for_worker', 'duplicate_check_skipped'):
                        result.update(status='failed', error_code='handoff_required')
                    elif helper_state == 'rolled_back' and preflight['action'] == 'deploy':
                        result.update(status='failed', error_code='release_rolled_back')
                    elif helper_state == expected_state or actual['online_sha'] != preflight['baseline']['online_sha']:
                        result.update(status='uncertain', error_code='release_readback_failed')
                    else:
                        result.update(status='failed', error_code='release_failed')
            except ReleaseError as error:
                result.update(status='uncertain' if attempted else 'failed', error_code=error.code)
            except Exception:
                result.update(status='uncertain' if attempted else 'failed',
                              error_code='release_result_unknown' if attempted else 'release_failed')
            atomic_json(path, result)
            return result

    @staticmethod
    def _readback(preflight, actual):
        baseline = preflight['baseline']
        return (handoff_safe(actual) and actual['online_sha'] == preflight['candidate_sha']
                and actual['runtime_sha'] == preflight['candidate_sha'] and actual['rollback_verified']
                and actual['rollback_sha'] == baseline['online_sha']
                and actual['history_id'] == baseline['history_id']
                and actual['receipt_watermark'] >= baseline['receipt_watermark']
                and all(actual[field] == baseline[field] for field in BASELINE_FIELDS
                        if field not in ('online_sha', 'runtime_sha', 'rollback_sha')))


def trusted_file(path, expected_hash=None):
    """An administrator-installed helper/config, never a candidate-supplied path."""
    if os.name != 'posix':
        raise ReleaseError('controller_unavailable')
    for entry in (path, *path.parents):
        info = entry.lstat()
        if (stat.S_ISLNK(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022
                or (entry == path and not stat.S_ISREG(info.st_mode))):
            raise ReleaseError('controller_unavailable')
    if path.stat().st_size > 100_000:
        raise ReleaseError('controller_unavailable')
    if expected_hash and hashlib.sha256(path.read_bytes()).hexdigest() != expected_hash:
        raise ReleaseError('controller_unavailable')


class OriginalControllerRunner:
    """Reuse the installed controller and its exact locks, sandbox and tripwires.

    The controller/helper must first be installed by the existing, separately
    approved host process. SQL/dependency/config/deploy changes still return
    manual_review_required. This adapter cannot bootstrap the central redesign.
    No path, shell fragment or executable is taken from the console payload.
    """

    def __init__(self, *, github_fetch, archive_loader=None, module_loader=None):
        self.fetch, self.archive = github_fetch, archive_loader
        # Injection is for offline tests; production defaults validate fixed paths.
        self.module_loader = module_loader or self._installed

    @staticmethod
    def _installed():
        try:
            trusted_file(CONTROLLER_PATH, CONTROLLER_HASH)
            trusted_file(SETTINGS_PATH)
            spec = importlib.util.spec_from_file_location('_xcentral_installed_controller', CONTROLLER_PATH)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module, module.settings(str(SETTINGS_PATH)), CONTROLLER_HASH
        except Exception:
            raise ReleaseError('controller_unavailable') from None

    def capabilities(self):
        try:
            _, settings, digest = self.module_loader()
            if (settings.get('repository') != REPOSITORY or settings.get('branch') != 'main'
                    or settings.get('github_read_access_approved') is not True or not hash_value(digest)):
                raise ReleaseError('controller_unavailable')
            return {'deploy': callable(self.fetch) and callable(self.archive),
                    'rollback': callable(self.fetch), 'protocol': 1, 'helper_digest': digest,
                    'uses_original_controller': True}
        except Exception:
            return {'deploy': False, 'rollback': False, 'protocol': 1,
                    'helper_digest': None, 'uses_original_controller': True}

    def __call__(self, spec, *, checkpoint):
        if spec.get('action') not in TASK_KINDS or not sha(spec.get('candidate_sha')) or not callable(checkpoint):
            raise ReleaseError('invalid_release_payload')
        module, settings, _ = self.module_loader()
        candidate, baseline = spec['candidate_sha'], spec['baseline']
        owner_check = checkpoint

        class GuardedGitHub:
            def latest(inner, etag=None):
                owner_check()
                evidence = verify_ci(self.fetch, candidate, action=spec['action'])
                if evidence['digest'] != spec['ci']['digest']:
                    raise ReleaseError('preflight_changed')
                return candidate, None

            def archive(inner, commit):
                if commit != candidate or not callable(self.archive):
                    raise ReleaseError('controller_unavailable')
                owner_check()
                return self.archive(commit)

        class GuardedHost(module.Host):
            recovering = False

            def activate(inner, commit):
                if not inner.recovering:
                    owner_check(stage='after_intent')
                super().activate(commit)

        host = GuardedHost(settings)

        class GuardedController(module.Controller):
            def rollback(inner, transaction, reason):
                # Automatic safety recovery is the installed controller's
                # existing transaction recovery, not a new owner deployment.
                host.recovering = True
                return super().rollback(transaction, reason)

        controller = GuardedController(settings, GuardedGitHub(), host=host)
        checkpoint()
        if spec['action'] == 'deploy':
            # The old controller may debounce, refuse protected changes or roll
            # back. None of those results is converted into a successful deploy.
            return {'status': controller.cycle()}
        return self._rollback(module, controller, host, candidate, baseline, checkpoint)

    @staticmethod
    def _rollback(module, controller, host, candidate, baseline, checkpoint):
        # The exact same deployment and publication lock inodes serialize this
        # operation with the existing timer and manual controller. No DB restore.
        with module.lock(controller.root / 'deploy.lock') as acquired:
            if not acquired:
                return {'status': 'duplicate_check_skipped'}
            controller.state = json.loads(controller.state_path.read_text())
            with host.publication_lock() as held:
                if not held or host.worker_busy():
                    return {'status': 'waiting_for_worker'}
                checkpoint()
                if (host.current() != baseline['online_sha']
                        or controller.state.get('online_sha') != baseline['online_sha']
                        or controller.state.get('previous_sha') != candidate
                        or controller.state.get('transaction') or host.transition() or host.is_held()
                        or host.config_hash() != baseline['config_hash']):
                    raise ReleaseError('baseline_changed')
                marker = json.loads((host.release(candidate) / 'verified.json').read_text())
                if (marker.get('sha') != candidate
                        or module.manifest(host.release(candidate) / 'source') != marker.get('source_manifest')
                        or not host.healthy(candidate)):
                    raise ReleaseError('rollback_point_invalid')
                checkpoint()
                transaction = {'previous': baseline['online_sha'], 'target': candidate,
                               'started_at': module.stamp(), 'kind': 'owner_code_rollback'}
                controller.state.update(transaction=transaction, status='validating')
                controller.save()
                host.begin_switch(transaction)
                host.activate(candidate)
                if not host.healthy(candidate):
                    # Safety recovery does not require a live, expired owner task.
                    # It never resumes a publisher and a failed recovery is held.
                    host.recovering = True
                    host.activate(baseline['online_sha'])
                    recovered = host.healthy(baseline['online_sha'])
                    controller.state.update(online_sha=baseline['online_sha'], status='rollback_failed',
                                            rollback='failed', last_error='rollback_failed')
                    if not recovered:
                        host.hold()
                    controller.state.pop('transaction', None)
                    controller.save()
                    host.end_switch()
                    controller.event('rollback_failed', candidate)
                    return {'status': 'rollback_failed'}
                controller.state.update(online_sha=candidate, previous_sha=baseline['online_sha'],
                                        status='rolled_back', rollback='succeeded', last_error=None, pending=None)
                controller.state.pop('transaction', None)
                controller.save()
                host.end_switch()
                controller.event('rolled_back', candidate)
                return {'status': 'rolled_back'}
