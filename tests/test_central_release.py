"""Offline release control: no host services, real GitHub calls or deployments."""

import base64
import copy
from datetime import UTC, datetime, timedelta
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
import uuid

from xautoposter.central_release import (
    API, CONTROLLER_HASH, GitHubReadClient, OriginalControllerRunner, REQUIRED_STEPS,
    ReleaseError, ReleaseManager, ReleasePolicy, REPOSITORY, TASK_KINDS,
    WORKFLOW_PATH, load_authority, stamp, value_hash, verify_authority, verify_ci,
)
from xautoposter.central_control import Store
from xautoposter.database import Database

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 10, 27, 3, tzinfo=UTC)
CURRENT, CANDIDATE, PREVIOUS = 'a' * 40, 'b' * 40, 'c' * 40


def identifier():
    return str(uuid.uuid4())


def baseline():
    return {'observed_at': stamp(NOW), 'online_sha': CURRENT, 'runtime_sha': CURRENT,
            'config_hash': 'd' * 64, 'central_config_hash': 'e' * 64,
            'config_version': 3, 'applied_config_version': 3,
            'global_revision': 9, 'publication_revision': 7, 'ownership_epoch': 2,
            'global_paused': True, 'publication_paused': True, 'publication_owner': 'central',
            'active_publishers': 0, 'legacy_timer_active': False, 'legacy_timer_enabled': False,
            'legacy_worker_active': False, 'publisher_active': False, 'business_active': False, 'unresolved_submissions': 0,
            'launcher_verified': True, 'transition_pending': False, 'deployment_held': False,
            'rollback_sha': PREVIOUS, 'rollback_verified': True, 'schema_compatible': True,
            'history_id': 'fixture-history', 'receipt_watermark': 23}


def raw_authority(task_id, payload, *, kind='deploy_release', actor='owner:fixture', now=NOW):
    operation_id = identifier()
    return {'task_id': task_id, 'task_kind': kind, 'task_status': 'running', 'task_actor': actor,
            'task_payload_json': json.dumps(payload), 'cancel_requested': 0,
            'lease_expires_at': stamp(now + timedelta(minutes=5)), 'config_version': None,
            'max_attempts': 1, 'task_created_at': stamp(now), 'operation_id': operation_id,
            'operation_kind': 'enqueue_task', 'operation_created_at': stamp(now),
            'operation_request_hash': value_hash({'kind': kind, 'payload': payload,
                'config_version': None, 'max_attempts': 1, 'actor': actor}),
            'operation_response_json': json.dumps({'operation_id': operation_id,
                'task_id': task_id, 'kind': 'enqueue_task', 'accepted': True}),
            'audit_actor': actor, 'audit_kind': kind, 'audit_target_id': task_id,
            'audit_created_at': stamp(now)}


class GitHubFixture:
    def __init__(self):
        self.main = CANDIDATE
        self.requests = []
        self.run_id, self.attempt = 501, 1
        self.run_patch, self.job_patch = {}, None
        self.content = (ROOT / WORKFLOW_PATH).read_bytes()
        self.list_override = None
        self.fail = False

    def jobs(self, candidate):
        jobs = []
        for index, (name, commands) in enumerate(REQUIRED_STEPS.items(), 1):
            steps = [{'name': 'Run ' + command, 'status': 'completed', 'conclusion': 'success',
                      'number': number, 'started_at': stamp(NOW - timedelta(minutes=5)),
                      'completed_at': stamp(NOW - timedelta(minutes=4))}
                     for number, command in enumerate(commands, 1)]
            jobs.append({'id': 600 + index, 'run_id': self.run_id, 'head_sha': candidate,
                         'name': name, 'status': 'completed', 'conclusion': 'success',
                         'steps': steps, 'started_at': stamp(NOW - timedelta(minutes=5)),
                         'completed_at': stamp(NOW - timedelta(minutes=4))})
        if self.job_patch:
            self.job_patch(jobs)
        return jobs

    def __call__(self, path):
        self.requests.append(path)
        if self.fail:
            raise OSError('fixture secret must never enter a receipt')
        if path == API + '/branches/main':
            return {'name': 'main', 'commit': {'sha': self.main}}
        if path.startswith(API + '/compare/'):
            old = path.split('/compare/')[1].split('...')[0]
            return {'status': 'ahead', 'merge_base_commit': {'sha': old}}
        if path.startswith(API + '/contents/'):
            return {'path': WORKFLOW_PATH, 'type': 'file', 'encoding': 'base64',
                    'content': base64.b64encode(self.content).decode()}
        if path == API + '/actions/workflows/ci.yml':
            return {'id': 12, 'path': WORKFLOW_PATH, 'state': 'active'}
        if path.startswith(API + '/actions/workflows/ci.yml/runs?'):
            from urllib.parse import parse_qs, urlsplit
            self.candidate = parse_qs(urlsplit(path).query)['head_sha'][0]
            return self.list_override or {'total_count': 1, 'workflow_runs': [{'id': self.run_id}]}
        if path == API + '/actions/runs/' + str(self.run_id):
            return {'id': self.run_id, 'workflow_id': 12, 'path': WORKFLOW_PATH,
                    'head_sha': self.candidate, 'head_branch': 'main', 'event': 'push',
                    'head_repository': {'full_name': REPOSITORY}, 'status': 'completed',
                    'conclusion': 'success', 'run_attempt': self.attempt} | self.run_patch
        if path == API + '/actions/runs/' + str(self.run_id) + '/attempts/' + str(self.attempt) + '/jobs?per_page=100':
            return {'total_count': 4, 'jobs': self.jobs(self.candidate)}
        raise AssertionError('Unexpected GET ' + path)


class FakeRunner:
    def __init__(self, observed):
        self.observed = observed
        self.calls = []
        self.status = None
        self.before_switch = None
        self.after_switch = None
        self.crash = False

    def capabilities(self):
        return {'deploy': True, 'rollback': True, 'protocol': 1, 'helper_digest': CONTROLLER_HASH,
                'uses_original_controller': True}

    def __call__(self, spec, *, checkpoint):
        self.calls.append(copy.deepcopy(spec))
        if self.before_switch:
            self.before_switch()
        checkpoint()
        if self.crash:
            raise KeyboardInterrupt('fixture process loss')
        if self.status:
            return {'status': self.status, 'stdout': 'untrusted secret output never persisted'}
        self.observed.update(online_sha=spec['candidate_sha'], runtime_sha=spec['candidate_sha'],
                             rollback_sha=spec['baseline']['online_sha'])
        if self.after_switch:
            self.after_switch()
        return {'status': 'deployed' if spec['action'] == 'deploy' else 'rolled_back'}


@unittest.skipUnless(os.name == 'posix', 'Private root release manager is a Linux host component')
class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name).resolve() / 'releases'
        self.observed = baseline()
        self.github = GitHubFixture()
        self.runner = FakeRunner(self.observed)
        self.owner = {}
        self.now = NOW
        self.policy = ReleasePolicy(enabled=True, github_read_approved=True, execution_enabled=True)
        self.manager = ReleaseManager(state_dir=self.directory, github_fetch=self.github,
            authority_loader=lambda request_id: self.owner.get(request_id),
            observe=lambda: copy.deepcopy(self.observed), runner=self.runner,
            policy=self.policy, clock=lambda: self.now)

    def authorize(self, preflight, *, actor='owner:fixture'):
        task_id = identifier()
        payload = {'preflight_id': preflight['id'], 'preflight_digest': preflight['digest'],
                   'candidate_sha': preflight['candidate_sha']}
        self.owner[task_id] = raw_authority(task_id, payload, kind=TASK_KINDS[preflight['action']],
                                          actor=actor, now=self.now)
        return {'request_id': task_id, 'payload': payload, 'now': self.now}

    def preflight(self, action='deploy', candidate=CANDIDATE):
        return self.manager.preflight(action=action, candidate_sha=candidate,
                                      actor='owner:fixture', now=self.now)

    def test_exact_main_real_jobs_owner_task_and_actual_readback_are_required(self):
        preflight = self.preflight()
        self.assertTrue(preflight['eligible'], preflight['blockers'])
        self.assertEqual(len(preflight['ci']['jobs']), 4)
        self.assertTrue(all(job['steps'] > 0 for job in preflight['ci']['jobs']))
        request = self.authorize(preflight)
        response = self.manager.execute(**request)
        self.assertEqual(response['status'], 'succeeded', response)
        self.assertEqual(response['result']['observed']['online_sha'], CANDIDATE)
        self.assertTrue(response['result']['deployed'])
        self.assertFalse(response['result']['database_restored'])
        self.assertFalse(response['result']['publisher_resumed'])
        self.assertTrue(response['result']['needs_reconcile_before_resume'])
        self.assertEqual(self.manager.execute(**request), response)
        self.assertEqual(self.manager.receipt(request['request_id']), response)
        self.assertEqual(len(self.runner.calls), 1)
        self.assertTrue(all(path.startswith(API + '/') for path in self.github.requests))
        self.assertNotIn('secret', json.dumps(response))
        self.assertEqual((self.directory / 'receipts' / (request['request_id'] + '.json')).stat().st_mode & 0o777, 0o600)

    def test_no_dependencies_or_explicit_execution_policy_defaults_to_disabled(self):
        manager = ReleaseManager(state_dir=self.directory / 'disabled')
        result = manager.preflight(action='deploy', candidate_sha=CANDIDATE, actor='owner:fixture', now=NOW)
        self.assertFalse(result['eligible'])
        self.assertIn('release_disabled', result['blockers'])
        self.assertFalse(manager.capabilities()['deploy'])
        with self.assertRaisesRegex(ReleaseError, '^release_disabled$'):
            ReleaseManager(state_dir=self.directory / 'badttl', policy=ReleasePolicy(ttl_seconds=301))

    def test_zero_step_ci_quota_cancelled_latest_attempt_and_pr_checks_do_not_pass(self):
        patches = [
            lambda jobs: jobs[0].update(steps=[]),
            lambda jobs: jobs[1].update(conclusion='cancelled'),
            lambda jobs: jobs[2]['steps'][0].update(conclusion='skipped'),
            lambda jobs: jobs[3].update(head_sha=PREVIOUS),
            lambda jobs: jobs[3]['steps'].pop(),
            lambda jobs: jobs[0]['steps'].append(dict(jobs[0]['steps'][0])),
        ]
        for patch in patches:
            with self.subTest(patch=patch):
                self.github.job_patch = patch
                self.assertIn('ci_not_passed', self.preflight()['blockers'])
        self.github.job_patch = None
        for run_patch in ({'conclusion': 'cancelled', 'run_attempt': 2}, {'event': 'pull_request'},
                          {'head_branch': 'feature'}, {'head_sha': PREVIOUS}):
            with self.subTest(run_patch=run_patch):
                self.github.run_patch = run_patch
                self.assertFalse(self.preflight()['eligible'])
        self.github.run_patch = {}
        self.github.attempt = 2
        self.github.job_patch = lambda jobs: jobs[0].update(steps=[])
        self.assertFalse(self.preflight()['eligible'])
        self.assertTrue(any('/attempts/2/jobs?' in path for path in self.github.requests))

    def test_preserved_job_names_with_changed_workflow_and_unmerged_sha_are_blocked(self):
        self.github.content += b'\n# changed workflow\n'
        self.assertIn('workflow_changed', self.preflight()['blockers'])
        self.github.content = (ROOT / WORKFLOW_PATH).read_bytes()
        self.github.main = PREVIOUS
        self.assertIn('candidate_not_main', self.preflight()['blockers'])
        self.github.fail = True
        response = self.preflight()
        self.assertFalse(response['eligible'])
        self.assertNotIn('fixture secret', json.dumps(response))

    def test_preflight_expires_owner_is_not_worker_actor_and_cancel_blocks_actual_switch(self):
        request = self.authorize(self.preflight())
        self.now += timedelta(seconds=181)
        request['now'] = self.now
        self.observed['observed_at'] = stamp(self.now)
        response = self.manager.execute(**request)
        self.assertEqual(response['error_code'], 'preflight_expired')
        self.assertEqual(self.runner.calls, [])

        self.now = NOW
        self.observed['observed_at'] = stamp(NOW)
        for update in ({'operation_request_hash': 'f' * 64}, {'task_actor': 'system:planner'},
                       {'cancel_requested': True}, {'lease_expires_at': stamp(NOW - timedelta(seconds=1))}):
            request = self.authorize(self.preflight())
            self.owner[request['request_id']].update(update)
            response = self.manager.execute(**request)
            self.assertEqual(response['status'], 'failed')
            self.assertEqual(self.runner.calls, [])
        request = self.authorize(self.preflight())
        self.runner.before_switch = lambda: self.owner[request['request_id']].update(cancel_requested=True)
        response = self.manager.execute(**request)
        self.assertEqual(response['status'], 'uncertain')
        self.assertEqual(response['error_code'], 'lease_lost')
        self.assertEqual(self.observed['online_sha'], CURRENT)

    def test_main_ci_attempt_config_and_pause_changes_invalidate_fresh_preflight(self):
        changes = [lambda: setattr(self.github, 'main', PREVIOUS),
                   lambda: setattr(self.github, 'attempt', 2),
                   lambda: self.observed.update(config_hash='f' * 64),
                   lambda: self.observed.update(global_revision=10),
                   lambda: self.observed.update(global_paused=False),
                   lambda: self.observed.update(active_publishers=1),
                   lambda: self.observed.update(legacy_timer_enabled=True),
                   lambda: self.observed.update(unresolved_submissions=1)]
        for change in changes:
            with self.subTest(change=change):
                self.observed.clear()
                self.observed.update(baseline())
                self.github.main, self.github.attempt = CANDIDATE, 1
                request = self.authorize(self.preflight())
                change()
                response = self.manager.execute(**request)
                self.assertEqual(response['status'], 'failed', response)
                self.assertEqual(self.runner.calls, [])

    def test_postcheck_disagreement_cannot_be_a_successful_deploy(self):
        changes = [lambda: self.observed.update(runtime_sha=CURRENT),
                   lambda: self.observed.update(config_hash='f' * 64),
                   lambda: self.observed.update(global_paused=False),
                   lambda: self.observed.update(active_publishers=2),
                   lambda: self.observed.update(legacy_timer_active=True),
                   lambda: self.observed.update(receipt_watermark=22),
                   lambda: self.observed.update(history_id='restored-database')]
        for change in changes:
            with self.subTest(change=change):
                self.observed.clear()
                self.observed.update(baseline())
                request = self.authorize(self.preflight())
                self.runner.after_switch = change
                response = self.manager.execute(**request)
                self.assertEqual(response['status'], 'uncertain')
                self.assertFalse(response['result']['deployed'])
                self.assertEqual(response['error_code'], 'release_readback_failed')

    def test_protected_or_debouncing_original_controller_does_not_become_green(self):
        for status, error in [('manual_review_required', 'protected_change'),
                              ('debouncing', 'handoff_required'), ('rolled_back', 'release_rolled_back')]:
            with self.subTest(status=status):
                self.runner.status = status
                response = self.manager.execute(**self.authorize(self.preflight()))
                self.assertEqual(response['status'], 'failed')
                self.assertEqual(response['error_code'], error)
                self.assertFalse(response['result']['deployed'])
                self.assertNotIn('untrusted secret', json.dumps(response))

    def test_crash_durable_intent_is_not_replayed_or_claimed_by_another_task(self):
        preflight = self.preflight()
        request = self.authorize(preflight)
        self.runner.crash = True
        with self.assertRaises(KeyboardInterrupt):
            self.manager.execute(**request)
        self.runner.crash = False
        receipt = self.manager.execute(**request)
        self.assertEqual(receipt['status'], 'uncertain')
        self.assertEqual(len(self.runner.calls), 1)
        other = self.manager.execute(**self.authorize(preflight))
        self.assertEqual(other['error_code'], 'preflight_consumed')
        with self.assertRaisesRegex(ReleaseError, '^idempotency_conflict$'):
            self.manager.execute(**(request | {'payload': request['payload'] | {'candidate_sha': PREVIOUS}}))

    def test_payload_path_shell_database_restore_and_preflight_tampering_are_rejected(self):
        request = self.authorize(self.preflight())
        for patch in ({'script': '/tmp/payload.sh'}, {'database_restore': True},
                      {'candidate_sha': 'main; true'}, {'preflight_id': '../../outside'}):
            with self.subTest(patch=patch), self.assertRaises(ReleaseError):
                self.manager.execute(**(request | {'payload': request['payload'] | patch}))
        path = self.manager.preflights / (request['payload']['preflight_id'] + '.json')
        stored = json.loads(path.read_text())
        stored['baseline']['global_revision'] += 1
        path.write_text(json.dumps(stored))
        response = self.manager.execute(**request)
        self.assertEqual(response['error_code'], 'preflight_changed')
        self.assertEqual(self.runner.calls, [])

    def test_socket_owner_authorized_boolean_is_not_an_immutable_owner_proof(self):
        request = self.authorize(self.preflight())
        self.owner[request['request_id']] = {'id': request['request_id'], 'kind': 'deploy_release',
            'actor': 'owner:fixture', 'status': 'running', 'payload': request['payload'],
            'owner_authorized': True, 'cancel_requested': False,
            'lease_until': stamp(NOW + timedelta(minutes=5))}
        response = self.manager.execute(**request)
        self.assertEqual(response['error_code'], 'owner_authorization_required')
        self.assertEqual(self.runner.calls, [])

    def test_only_verified_previous_main_version_can_code_rollback_preserving_pause_and_receipts(self):
        request = self.authorize(self.preflight('rollback', PREVIOUS))
        self.observed['receipt_watermark'] += 2
        response = self.manager.execute(**request)
        self.assertEqual(response['status'], 'succeeded', response)
        self.assertEqual(response['result']['observed']['online_sha'], PREVIOUS)
        self.assertEqual(response['result']['observed']['rollback_sha'], CURRENT)
        self.assertTrue(response['result']['observed']['global_paused'])
        self.assertFalse(response['result']['observed']['legacy_timer_enabled'])
        self.assertEqual(response['result']['observed']['receipt_watermark'], 25)
        self.assertTrue(any('/compare/' + PREVIOUS + '...' in path for path in self.github.requests))

    def test_symlink_state_and_non_private_existing_directory_fail_closed(self):
        public = Path(self.temp.name).resolve() / 'public'
        public.mkdir(mode=0o755)
        if os.name == 'posix':
            with self.assertRaisesRegex(ReleaseError, '^release_disabled$'):
                ReleaseManager(state_dir=public)
            alias = Path(self.temp.name).resolve() / 'alias'
            alias.symlink_to(self.directory)
            with self.assertRaisesRegex(ReleaseError, '^release_disabled$'):
                ReleaseManager(state_dir=alias)


class GitHubClientTests(unittest.TestCase):
    def test_only_get_to_fixed_repo_and_no_redirect_or_token_in_diagnostics(self):
        requests = []
        class Opener:
            def open(self, request, timeout):
                requests.append(request)
                return io.BytesIO(b'{"ok":true}')
        client = GitHubReadClient(token_loader=lambda: 'fixture-private-token', approved=True, opener=Opener())
        self.assertTrue(client(API + '/branches/main')['ok'])
        self.assertEqual(requests[0].get_method(), 'GET')
        self.assertEqual(requests[0].full_url, 'https://api.github.com' + API + '/branches/main')
        for path in ('https://evil.invalid/', '/repos/other/project/actions/runs', API + '/x\nInjected: yes'):
            with self.assertRaisesRegex(ReleaseError, '^github_unavailable$'):
                client(path)
        with self.assertRaisesRegex(ReleaseError, '^github_unavailable$'):
            GitHubReadClient(opener=Opener())(API + '/branches/main')


class ImmutableOwnerProofTests(unittest.TestCase):
    def setUp(self):
        self.db = Database('sqlite:///:memory:')
        self.addCleanup(self.db.close)
        self.control = Store(self.db)
        self.control.initialize_local()
        self.payload = {'module': 'publisher', 'action': 'stop'}
        result = self.control.enqueue_task(kind='service_action', payload=self.payload,
            operation_id=identifier(), now=NOW, actor='owner:fixture', max_attempts=1)
        self.task_id = result['task_id']
        self.task = self.control.claim(now=NOW, kinds=('service_action',), lease_seconds=60)

    def test_real_store_join_hash_receipt_and_audit_prove_owner_intent(self):
        raw = load_authority(self.db, self.task_id, kinds=('service_action',))
        actual = verify_authority(raw, self.task_id, self.payload, NOW, kinds=('service_action',))
        self.assertEqual(actual['id'], self.task_id)
        self.assertEqual(actual['actor'], 'owner:fixture')
        self.assertEqual(actual['payload'], self.payload)
        self.assertIsNone(load_authority(self.db, self.task_id, kinds=('deploy_release',)))

    def test_changed_task_payload_or_missing_immutable_owner_audit_is_rejected(self):
        raw = load_authority(self.db, self.task_id)
        for patch in ({'operation_request_hash': 'f' * 64}, {'audit_actor': 'system:planner'},
                      {'audit_target_id': identifier()}, {'max_attempts': 3},
                      {'task_payload_json': '{"module":"publisher","action":"start"}'},
                      {'operation_response_json': '{}'}, {'audit_created_at': stamp(NOW - timedelta(days=1))}):
            with self.subTest(patch=patch), self.assertRaisesRegex(ReleaseError, '^owner_authorization_required$'):
                verify_authority(raw | patch, self.task_id, self.payload, NOW)
        # This is a root-only corruption fixture. Application roles are denied
        # deletion by the real PostgreSQL installer/native role tests.
        self.db.execute('DELETE FROM central_audit WHERE target_id=?', (self.task_id,))
        self.assertIsNone(load_authority(self.db, self.task_id))

    def test_owner_cancel_and_expired_lease_are_live_checks_after_owner_approval(self):
        self.control.request_cancel(task_id=self.task_id, expected_revision=self.task['revision'],
            operation_id=identifier(), now=NOW, actor='owner:fixture')
        with self.assertRaisesRegex(ReleaseError, '^lease_lost$'):
            verify_authority(load_authority(self.db, self.task_id), self.task_id, self.payload, NOW)

    @unittest.skipUnless(shutil.which('node') or os.environ.get('CENTRAL_TEST_NODE'),
                         'Actual JS enqueue/hash interop requires the existing Node CI runtime')
    def test_actual_javascript_enqueue_hash_and_enqueue_audit_survive_real_db_loader(self):
        # Invoke the actual console writer, not a rewritten hash implementation.
        # The tag below records its parameterized SQL; Python then persists those
        # exact values and exercises the real independent manager query/parser.
        program = r'''
import {webcrypto} from 'node:crypto';
import {createWorkflowService} from './cloud-console/central-workflow-service.mjs';
globalThis.crypto ??= webcrypto;
let text='';for await(const chunk of process.stdin)text+=chunk;
const input=JSON.parse(text),saved={};
async function tx(parts,...v){
 const q=parts.join('?').replace(/\s+/g,' ').trim();
 if(q.startsWith('SELECT revision FROM central_control'))return [{revision:1}];
 if(q.startsWith('SELECT id,kind,request_hash,response_json'))return [];
 if(q.startsWith('INSERT INTO central_tasks')){
  const [id,kind,created_at,updated_at,payload_json,actor,config_version,max_attempts]=v;
  saved.task={id,kind,created_at,updated_at,payload_json,actor,config_version,max_attempts};return [];
 }
 if(q.startsWith('UPDATE central_control SET event_seq'))return [{event_seq:1}];
 if(q.startsWith('INSERT INTO central_events'))return [];
 if(q.startsWith('INSERT INTO central_operations')){
  const [id,kind,request_hash,response_json,created_at]=v;
  saved.operation={id,kind,request_hash,response_json,created_at};return [];
 }
 if(q.startsWith('INSERT INTO central_audit')){
  const [operation_id,actor,kind,target_id,created_at]=v;
  saved.audit={operation_id,actor,kind,target_id,created_at};return [];
 }
 throw Error('Unexpected actual console SQL');
}
const api=createWorkflowService({transaction:async(write,fn)=>fn(tx),clock:()=>Date.parse(input.now),
 env:{CENTRAL_MAINTENANCE_ENABLED:'true'}});
await api.enqueueTask({operation_id:input.operation_id,kind:'service_action',payload:input.payload,
 config_version:null,max_attempts:1},{producer:'console',sub:'owner:fixture',scopes:['central:read','central:write']});
process.stdout.write(JSON.stringify(saved));
'''
        result = subprocess.run([shutil.which('node') or os.environ['CENTRAL_TEST_NODE'],
            '--input-type=module', '-e', program], cwd=ROOT, input=json.dumps({
                'operation_id': identifier(), 'payload': self.payload, 'now': stamp(NOW)}),
            text=True, capture_output=True, timeout=15, check=True)
        values = json.loads(result.stdout)
        task, operation, audit = values['task'], values['operation'], values['audit']
        self.assertEqual(audit['kind'], 'enqueue_task')
        with self.db.transaction():
            self.db.execute('INSERT INTO central_tasks(id,kind,status,revision,attempt,created_at,updated_at,'
                'payload_json,actor,config_version,max_attempts,available_at,cancel_requested) '
                "VALUES(?,?,'queued',1,0,?,?,?,?,?,?,?,0)",
                (task['id'], task['kind'], task['created_at'], task['updated_at'], task['payload_json'],
                 task['actor'], task['config_version'], task['max_attempts'], task['created_at']))
            self.db.execute('INSERT INTO central_operations(id,kind,request_hash,response_json,created_at) VALUES(?,?,?,?,?)',
                (operation['id'], operation['kind'], operation['request_hash'], operation['response_json'], operation['created_at']))
            self.db.execute('INSERT INTO central_audit(operation_id,actor,kind,target_id,created_at) VALUES(?,?,?,?,?)',
                (audit['operation_id'], audit['actor'], audit['kind'], audit['target_id'], audit['created_at']))
        self.control.claim(now=NOW, kinds=('service_action',), lease_seconds=60)
        raw = load_authority(self.db, task['id'], kinds=('service_action',))
        proof = verify_authority(raw, task['id'], self.payload, NOW, kinds=('service_action',))
        self.assertEqual(proof['operation_id'], operation['id'])
        self.assertEqual(proof['payload'], self.payload)
        with self.assertRaisesRegex(ReleaseError, '^owner_authorization_required$'):
            verify_authority(raw, task['id'], {'module': 'publisher', 'action': 'start'}, NOW)


@unittest.skipUnless(os.name == 'posix', 'Installed Linux controller uses POSIX publication locks')
class OriginalControllerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        spec = importlib.util.spec_from_file_location('fixture_original_controller', ROOT / 'deploy/autodeploy/controller.py')
        self.original = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.original)
        self.assertEqual(hashlib.sha256((ROOT / 'deploy/autodeploy/controller.py').read_bytes()).hexdigest(), CONTROLLER_HASH)
        self.github = GitHubFixture()
        self.cfg = {'repository': REPOSITORY, 'branch': 'main', 'github_read_access_approved': True,
                    'release_root': str(self.root / 'release'), 'state_root': str(self.root / 'state'),
                    'production_config': str(self.root / 'settings.json'),
                    'release_lock': str(self.root / 'release.lock'), 'hourly_lock': str(self.root / 'hourly.lock'),
                    'stable_seconds': 0}
        self.state = Path(self.cfg['state_root'])
        self.state.mkdir()
        self.release = Path(self.cfg['release_root'])
        self.release.mkdir()
        (self.release / 'staging').mkdir()
        (self.release / 'releases').mkdir()
        Path(self.cfg['production_config']).write_text('{}')
        self.events = []
        self.protected = True
        self.health = {}
        fixture = self
        class OfflineHost(self.original.Host):
            def worker_busy(self):
                return False
            def prepare(self, commit, data, previous):
                fixture.events.append('original_prepare')
                if fixture.protected:
                    return ['database_change', 'dependency_change']
                fixture.make_release(commit)
                return []
            def healthy(self, commit):
                fixture.events.append(('unprivileged_health', commit))
                return fixture.health.get(commit, True)
        self.module = SimpleNamespace(**{name: getattr(self.original, name) for name in
            ('Controller', 'lock', 'manifest', 'stamp')}, Host=OfflineHost)
        self.runner = OriginalControllerRunner(github_fetch=self.github, archive_loader=lambda commit: b'fixture archive',
            module_loader=lambda: (self.module, self.cfg, CONTROLLER_HASH))
        self.make_release(CURRENT)
        self.make_release(PREVIOUS)
        (self.release / 'current').symlink_to(self.release / 'releases' / CURRENT)
        self.saved_state = {'online_sha': CURRENT, 'previous_sha': PREVIOUS, 'failed': {},
                            'pending': {'sha': CANDIDATE, 'since': 0}}
        self.save_state()

    def make_release(self, commit):
        location = self.release / 'releases' / commit
        (location / 'source').mkdir(parents=True)
        (location / 'source/code.py').write_text('fixture = True\n')
        (location / 'verified.json').write_text(json.dumps({'sha': commit,
            'source_manifest': self.original.manifest(location / 'source')}))

    def save_state(self):
        (self.state / 'state.json').write_text(json.dumps(self.saved_state))

    def run_spec(self, action='deploy', target=CANDIDATE, checkpoint=None):
        observed = baseline()
        observed['config_hash'] = self.original.file_hash(self.cfg['production_config'])
        spec = {'action': action, 'candidate_sha': target, 'baseline': observed,
                'ci': verify_ci(self.github, target, action=action)}
        return self.runner(spec, checkpoint=checkpoint or (lambda **kwargs: None))

    def test_original_protected_change_is_respected_and_never_switches(self):
        result = self.run_spec()
        self.assertEqual(result['status'], 'manual_review_required')
        self.assertEqual((self.release / 'current').resolve().name, CURRENT)
        state = json.loads((self.state / 'state.json').read_text())
        self.assertEqual(state['last_error'], 'protected_change')
        self.assertIn('original_prepare', self.events)
        self.assertFalse(any(isinstance(event, tuple) for event in self.events))

    def test_original_deploy_pointer_uses_existing_controller_locks_and_transition_checkpoint(self):
        self.protected = False
        calls = []
        result = self.run_spec(checkpoint=lambda **kwargs: calls.append(kwargs))
        self.assertEqual(result['status'], 'deployed')
        self.assertEqual((self.release / 'current').resolve().name, CANDIDATE)
        self.assertIn({'stage': 'after_intent'}, calls)
        self.assertTrue((self.root / 'release.lock').exists())
        self.assertTrue((self.root / 'hourly.lock').exists())
        self.assertTrue((self.state / 'deploy.lock').exists())
        self.assertFalse((self.release / 'transition.json').exists())

    def test_failed_original_health_can_recover_previous_without_expired_owner_reauthorization(self):
        self.protected = False
        self.health[CANDIDATE] = False
        switches = []
        def checkpoint(**kwargs):
            if kwargs.get('stage') == 'after_intent':
                switches.append('switch')
                if len(switches) > 1:
                    raise ReleaseError('lease_lost')
        result = self.run_spec(checkpoint=checkpoint)
        self.assertEqual(result['status'], 'rolled_back')
        self.assertEqual((self.release / 'current').resolve().name, CURRENT)
        self.assertEqual(len(switches), 1)

    def test_code_rollback_does_not_touch_config_history_or_enable_any_service(self):
        history = self.root / 'publish-receipts.jsonl'
        history.write_text('{"remote_id":"already-published"}\n')
        before = history.read_bytes(), Path(self.cfg['production_config']).read_bytes()
        result = self.run_spec('rollback', PREVIOUS)
        self.assertEqual(result['status'], 'rolled_back')
        self.assertEqual((self.release / 'current').resolve().name, PREVIOUS)
        self.assertEqual(before, (history.read_bytes(), Path(self.cfg['production_config']).read_bytes()))
        state = json.loads((self.state / 'state.json').read_text())
        self.assertEqual(state['online_sha'], PREVIOUS)
        self.assertEqual(state['previous_sha'], CURRENT)
        self.assertFalse((self.release / 'transition.json').exists())

    def test_rollback_rejects_tampered_version_and_failed_health_before_switch(self):
        (self.release / 'releases' / PREVIOUS / 'source/code.py').write_text('tampered')
        with self.assertRaisesRegex(ReleaseError, '^rollback_point_invalid$'):
            self.run_spec('rollback', PREVIOUS)
        self.assertEqual((self.release / 'current').resolve().name, CURRENT)

    def test_uninstalled_controller_has_no_live_capability(self):
        def missing():
            raise OSError('not installed')
        runner = OriginalControllerRunner(github_fetch=self.github, archive_loader=lambda commit: b'', module_loader=missing)
        self.assertFalse(runner.capabilities()['deploy'])
        self.assertFalse(runner.capabilities()['rollback'])


if __name__ == '__main__':
    unittest.main()
