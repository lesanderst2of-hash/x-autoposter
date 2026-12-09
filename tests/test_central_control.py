"""Offline central-control invariants. No provider or publishing calls."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import tempfile
import threading
import unittest
import uuid

from xautoposter.central_control import CentralControlError, MODULES, Store, enabled, request_hash
from xautoposter.database import Database

NOW = datetime(2026, 10, 26, 12, tzinfo=UTC)
ROOT = Path(__file__).resolve().parents[1]


def operation():
    return str(uuid.uuid4())


class CentralControlTests(unittest.TestCase):
    def setUp(self):
        self.db = Database('sqlite:///:memory:')
        self.addCleanup(self.db.close)
        self.store = Store(self.db)
        self.store.initialize_local()

    def queued(self):
        return self.store.enqueue_diagnostic(operation_id=operation(), now=NOW)['task_id']

    def claimed(self):
        task_id = self.queued()
        row = self.store.claim(now=NOW)
        self.assertEqual(row['id'], task_id)
        return row

    def test_feature_defaults_off_and_constructor_performs_no_ddl(self):
        self.assertFalse(enabled({}))
        self.assertFalse(enabled({'CENTRAL_CONTROL_ENABLED': 'True'}))
        self.assertTrue(enabled({'CENTRAL_CONTROL_ENABLED': 'true'}))
        db = Database('sqlite:///:memory:')
        self.addCleanup(db.close)
        empty = Store(db)
        self.assertEqual(db.rows("SELECT name FROM sqlite_master WHERE type='table'"), [])
        with self.assertRaisesRegex(CentralControlError, '^central_control_unavailable$'):
            empty.publication_guard(NOW)
        self.assertEqual(db.rows("SELECT name FROM sqlite_master WHERE type='table'"), [])

    def test_initial_state_paused_observation_unknown_and_unimplemented_modules_unknown(self):
        state = self.store.state(NOW)
        self.assertEqual(state['publication']['scope'], 'new_submissions_only')
        self.assertTrue(state['publication']['desired_paused'])
        self.assertIsNone(state['publication']['observed_paused'])
        self.assertEqual(state['publication']['status'], 'pending')
        self.assertEqual(tuple(m['module'] for m in state['modules']), MODULES)
        self.assertTrue(all(m['status'] == 'unknown' for m in state['modules']))
        self.assertFalse(next(m for m in state['modules'] if m['module'] == 'gemini_text')['implemented'])

    def test_complete_module_catalog_does_not_claim_unimplemented_connections(self):
        expected = {'central_worker', 'console', 'authentication', 'api_access', 'database', 'postbox',
            'tikhub_xiaohongshu', 'tikhub_zhihu', 'tikhub_bilibili', 'tikhub_x', 'topics',
            'gemini_text', 'gemini_image', 'media', 'drafts', 'scheduler', 'publisher', 'buffer',
            'server', 'budget', 'configuration', 'deployment', 'backups', 'alerts', 'analytics', 'mcp'}
        modules = self.store.state(NOW)['modules']
        self.assertEqual({row['module'] for row in modules}, expected)
        self.assertEqual(len(modules), len(expected))
        self.assertEqual({row['module'] for row in modules if row['implemented']}, {'central_worker', 'publisher', 'postbox'})
        for row in modules:
            if not row['implemented']:
                self.assertEqual(row['status'], 'unknown')
                self.assertIsNone(row['observed_at'])

    def test_idempotent_control_cas_and_observation_only_at_actual_guard(self):
        self.store.apply_config(version=1, now=NOW)
        self.store.set_switch(module='global', paused=False, expected_revision=1, operation_id=operation(), now=NOW)
        op = operation()
        response = self.store.set_publication(paused=False, expected_revision=1, operation_id=op, now=NOW)
        self.assertEqual(response, self.store.set_publication(
            paused=False, expected_revision=1, operation_id=op, now=NOW + timedelta(seconds=1)))
        self.assertEqual(self.store.state(NOW)['publication']['revision'], 2)
        self.assertIsNone(self.store.state(NOW)['publication']['observed_paused'])
        with self.assertRaisesRegex(CentralControlError, '^idempotency_conflict$'):
            self.store.set_publication(paused=True, expected_revision=1, operation_id=op, now=NOW)
        with self.assertRaisesRegex(CentralControlError, '^revision_conflict$'):
            self.store.set_publication(paused=True, expected_revision=1, operation_id=operation(), now=NOW)
        self.assertTrue(self.store.publication_guard(NOW))
        observed = self.store.state(NOW)['publication']
        self.assertEqual(observed['observed_revision'], 2)
        self.assertFalse(observed['observed_paused'])
        self.assertEqual(observed['status'], 'observed')
        self.store.set_publication(paused=True, expected_revision=2, operation_id=operation(), now=NOW)
        pending = self.store.state(NOW)['publication']
        self.assertEqual(pending['status'], 'pending')
        self.assertFalse(pending['observed_paused'])
        self.assertFalse(self.store.publication_guard(NOW))
        self.assertTrue(self.store.state(NOW)['publication']['observed_paused'])

    def test_publication_observation_goes_stale_and_does_not_claim_remote_cancel(self):
        self.assertFalse(self.store.publication_guard(NOW))
        state = self.store.state(NOW + timedelta(seconds=91))
        self.assertEqual(state['publication']['status'], 'stale')
        self.assertEqual(next(m for m in state['modules'] if m['module'] == 'publisher')['status'], 'stale')
        self.assertNotIn('remote_cancelled', json.dumps(state))

    def test_diagnostic_idempotency_and_fixed_results_without_observing_publisher(self):
        op = operation()
        response = self.store.enqueue_diagnostic(operation_id=op, now=NOW)
        self.assertEqual(response, self.store.enqueue_diagnostic(operation_id=op, now=NOW))
        self.assertEqual(len(self.store.state(NOW)['tasks']), 1)
        claimed = self.store.claim(now=NOW)
        completed = self.store.finish(task_id=claimed['id'], lease_token=claimed['lease_token'], now=NOW)
        self.assertEqual(completed['status'], 'succeeded')
        self.assertEqual(completed['result'], {'kind': 'diagnostic_snapshot', 'scope': 'central_control_only',
            'database': 'ok', 'publication_revision': 1, 'desired_paused': True, 'external_calls': 0})
        self.assertIsNone(self.store.state(NOW)['publication']['observed_at'])
        public = json.dumps(self.store.state(NOW))
        self.assertNotIn(claimed['lease_token'], public)
        self.assertNotIn('lease_token', public)
        self.assertIsNone(self.store.claim(now=NOW))

    def test_task_revision_is_independent_from_publication_revision(self):
        self.store.set_publication(paused=False, expected_revision=1, operation_id=operation(), now=NOW)
        accepted = self.store.enqueue_diagnostic(operation_id=operation(), now=NOW)
        self.assertEqual(self.store.task(accepted['task_id'])['revision'], 1)
        task = self.store.claim(now=NOW)
        self.assertEqual(task['revision'], 2)
        result = self.store.finish(task_id=task['id'], lease_token=task['lease_token'], now=NOW)
        self.assertEqual(result['revision'], 3)
        self.assertEqual(result['result']['publication_revision'], 2)
        self.assertFalse(result['result']['desired_paused'])

    def test_unknown_operation_kind_cannot_reuse_identifier(self):
        op = operation()
        self.store.enqueue_diagnostic(operation_id=op, now=NOW)
        with self.assertRaisesRegex(CentralControlError, '^idempotency_conflict$'):
            self.store.set_publication(paused=False, expected_revision=1, operation_id=op, now=NOW)

    def test_queued_cancellation_is_cas_and_running_work_cannot_be_cancelled(self):
        task_id = self.queued()
        op = operation()
        cancelled = self.store.cancel_task(task_id=task_id, expected_revision=1, operation_id=op, now=NOW)
        self.assertEqual(cancelled['status'], 'cancelled')
        self.assertEqual(cancelled, self.store.cancel_task(task_id=task_id, expected_revision=1, operation_id=op, now=NOW))
        self.assertIsNone(self.store.claim(now=NOW))
        active = self.claimed()
        with self.assertRaisesRegex(CentralControlError, '^task_not_cancellable$'):
            self.store.cancel_task(task_id=active['id'], expected_revision=active['revision'], operation_id=operation(), now=NOW)
        with self.assertRaisesRegex(CentralControlError, '^revision_conflict$'):
            self.store.cancel_task(task_id=active['id'], expected_revision=1, operation_id=operation(), now=NOW)

    def test_expiry_fences_old_completion_before_and_after_recovery(self):
        old = self.claimed()
        later = NOW + timedelta(seconds=30)
        with self.assertRaisesRegex(CentralControlError, '^lease_lost$'):
            self.store.finish(task_id=old['id'], lease_token=old['lease_token'], now=later)
        self.assertEqual(self.store.recover_expired(later), 1)
        self.assertEqual(self.store.recover_expired(later), 0)
        new = self.store.claim(now=later)
        self.assertEqual(new['id'], old['id'])
        self.assertNotEqual(new['lease_token'], old['lease_token'])
        self.assertEqual(new['attempt'], 2)
        with self.assertRaisesRegex(CentralControlError, '^lease_lost$'):
            self.store.finish(task_id=old['id'], lease_token=old['lease_token'], now=later)
        self.assertEqual(self.store.task(old['id'])['status'], 'running')
        self.assertEqual(self.store.finish(task_id=new['id'], lease_token=new['lease_token'], now=later)['status'], 'succeeded')

    def test_renewal_extends_lease_and_invalid_tokens_cannot_renew(self):
        task = self.claimed()
        with self.assertRaisesRegex(CentralControlError, '^lease_lost$'):
            self.store.renew(task_id=task['id'], lease_token=operation(), now=NOW)
        renewed = self.store.renew(task_id=task['id'], lease_token=task['lease_token'], now=NOW + timedelta(seconds=20))
        self.assertEqual(renewed['revision'], task['revision'] + 1)
        self.assertEqual(self.store.recover_expired(NOW + timedelta(seconds=31)), 0)
        self.assertEqual(self.store.finish(task_id=task['id'], lease_token=task['lease_token'], now=NOW + timedelta(seconds=31))['status'], 'succeeded')

    def test_failure_receipt_has_only_fixed_code_and_no_sensitive_payload_is_persisted(self):
        task = self.claimed()
        secret = 'Bearer synthetic-sensitive-secret postgres://private:password@host/database'
        with self.assertRaisesRegex(CentralControlError, '^invalid_task_result$'):
            self.store.finish(task_id=task['id'], lease_token=task['lease_token'], now=NOW,
                              succeeded=False, error_code=secret)
        failed = self.store.finish(task_id=task['id'], lease_token=task['lease_token'], now=NOW,
                                   succeeded=False, error_code='diagnostic_failed')
        self.assertEqual(failed['error_code'], 'diagnostic_failed')
        self.assertIsNone(failed['result'])
        for table in ('control', 'operations', 'tasks', 'events', 'modules'):
            self.assertNotIn(secret, json.dumps(self.db.rows('SELECT * FROM central_' + table)))

    def test_database_errors_are_redacted_and_transaction_rolls_back(self):
        original = self.db.execute
        def fail_event(query, params=()):
            if 'INSERT INTO central_events' in query:
                raise RuntimeError('postgres://private:secret@db auth=Bearer sensitive')
            return original(query, params)
        self.db.execute = fail_event
        with self.assertRaisesRegex(CentralControlError, '^central_control_unavailable$'):
            self.store.set_publication(paused=False, expected_revision=1, operation_id=operation(), now=NOW)
        self.db.execute = original
        self.assertEqual(self.store.state(NOW)['publication']['revision'], 1)
        self.assertEqual(self.db.rows('SELECT * FROM central_operations'), [])

    def test_module_freshness_future_clock_and_unsupported_modules(self):
        self.store.heartbeat(module='central_worker', status='ok', now=NOW)
        def module(at):
            return next(m for m in self.store.state(at)['modules'] if m['module'] == 'central_worker')
        self.assertEqual(module(NOW)['status'], 'ok')
        self.assertEqual(module(NOW + timedelta(seconds=90))['status'], 'ok')
        self.assertEqual(module(NOW + timedelta(seconds=91))['status'], 'stale')
        self.assertEqual(module(NOW - timedelta(seconds=6))['status'], 'unknown')
        with self.assertRaisesRegex(CentralControlError, '^invalid_module$'):
            self.store.heartbeat(module='unregistered_module', status='ok', now=NOW)
        self.store.heartbeat(module='central_worker', status='error', error_code='diagnostic_failed', now=NOW)
        self.assertEqual(module(NOW)['status'], 'error')

    def test_event_cursor_is_bounded_monotonic_and_contains_no_result_or_lease_payload(self):
        self.queued()
        task = self.store.claim(now=NOW)
        self.store.finish(task_id=task['id'], lease_token=task['lease_token'], now=NOW)
        first = self.store.events(limit=1)
        self.assertTrue(first['has_more'])
        second = self.store.events(after=first['next_cursor'], limit=1)
        third = self.store.events(after=second['next_cursor'], limit=1)
        self.assertEqual([p['events'][0]['seq'] for p in (first, second, third)], [1, 2, 3])
        self.assertFalse(third['has_more'])
        self.assertEqual(self.store.events(after=3)['events'], [])
        self.assertEqual(self.store.events(after=3)['next_cursor'], 3)
        self.assertNotIn(task['lease_token'], json.dumps([first, second, third]))
        for invalid in (-1, True, 1.5, 2**31):
            with self.assertRaisesRegex(CentralControlError, '^invalid_cursor$'):
                self.store.events(after=invalid)
        with self.assertRaisesRegex(CentralControlError, '^invalid_limit$'):
            self.store.events(limit=101)

    def test_invalid_requests_do_not_create_records(self):
        for paused in ('false', 0, None):
            with self.assertRaisesRegex(CentralControlError, '^invalid_publication_state$'):
                self.store.set_publication(paused=paused, expected_revision=1, operation_id=operation(), now=NOW)
        for rev in (0, True, '1'):
            with self.assertRaisesRegex(CentralControlError, '^invalid_revision$'):
                self.store.set_publication(paused=False, expected_revision=rev, operation_id=operation(), now=NOW)
        with self.assertRaisesRegex(CentralControlError, '^invalid_identifier$'):
            self.store.enqueue_diagnostic(operation_id='../../token', now=NOW)
        self.assertEqual(self.db.rows('SELECT * FROM central_operations'), [])

    def test_request_hash_matches_canonical_cross_language_contract(self):
        import hashlib
        self.assertEqual(request_hash({'kind': 'set_publication', 'paused': False, 'expected_revision': 1}),
            hashlib.sha256(b'{"expected_revision":1,"kind":"set_publication","paused":false}').hexdigest())


class CentralOperationsTests(unittest.TestCase):
    setUp = CentralControlTests.setUp
    def test_global_and_module_switches_override_legacy_publication_and_pending_config(self):
        self.store.set_publication(paused=False, expected_revision=1, operation_id=operation(), now=NOW)
        self.assertFalse(self.store.publication_guard(NOW))
        self.store.apply_config(version=1, now=NOW)
        self.assertFalse(self.store.publication_guard(NOW))
        self.store.set_switch(module='global', paused=False, expected_revision=1, operation_id=operation(), now=NOW)
        self.assertTrue(self.store.publication_guard(NOW))
        self.store.set_switch(module='publisher', paused=True, expected_revision=1, operation_id=operation(), now=NOW)
        self.assertFalse(self.store.publication_guard(NOW))
        self.assertTrue(self.store.side_effect_guard(module='gemini_text', action='generate', now=NOW, config_version=1))
        self.store.set_config(value={}, expected_version=1, operation_id=operation(), now=NOW)
        self.assertFalse(self.store.side_effect_guard(module='gemini_text', action='generate', now=NOW, config_version=1))

    def test_config_cas_applied_readback_and_owner_audit(self):
        receipt = self.store.set_config(value={'gemini': {'style': '解释背景'}}, expected_version=1,
            operation_id=operation(), actor='owner:alice', now=NOW)
        self.assertEqual(receipt['desired_version'], 2)
        self.assertEqual(self.store.config_state()['status'], 'pending')
        with self.assertRaisesRegex(CentralControlError, '^revision_conflict$'):
            self.store.apply_config(version=1, now=NOW)
        applied = self.store.apply_config(version=2, now=NOW)
        self.assertEqual(applied['status'], 'applied')
        self.assertEqual(applied['applied']['gemini']['style'], '解释背景')
        self.assertEqual(self.store.audit()[0]['actor'], 'owner:alice')
        with self.assertRaisesRegex(CentralControlError, '^configuration_contains_secret$'):
            self.store.set_config(value={'gemini': {'api_key': 'no'}}, expected_version=2,
                operation_id=operation(), now=NOW)

    def test_generic_tasks_payload_audit_and_retry_delay(self):
        operation_id = operation()
        args = dict(kind='build_topics', payload={'limit': 3}, config_version=1,
                    operation_id=operation_id, actor='owner:alice', now=NOW)
        accepted = self.store.enqueue_task(**args)
        self.assertEqual(self.store.enqueue_task(**args), accepted)
        task = self.store.claim(now=NOW)
        self.assertEqual(task['payload'], {'limit': 3})
        self.assertEqual(task['actor'], 'owner:alice')
        retry = self.store.finish_result(task_id=task['id'], lease_token=task['lease_token'], now=NOW,
            error_code='provider_rate_limited', retryable=True, retry_delay_seconds=10)
        self.assertEqual(retry['status'], 'queued')
        self.assertIsNone(self.store.claim(now=NOW))
        task = self.store.claim(now=NOW + timedelta(seconds=10))
        complete = self.store.finish_result(task_id=task['id'], lease_token=task['lease_token'],
            now=NOW + timedelta(seconds=10), result={'topics': 3})
        self.assertEqual(complete['result'], {'topics': 3})
        self.assertNotIn('lease_token', complete)

    def test_external_task_expiry_is_uncertain_and_not_automatically_claimed(self):
        self.store.enqueue_task(kind='generate_text', payload={'topic_id': operation()},
                                operation_id=operation(), now=NOW)
        task = self.store.claim(now=NOW)
        self.assertEqual(self.store.recover_expired(NOW + timedelta(seconds=30)), 1)
        self.assertEqual(self.store.task(task['id'])['status'], 'uncertain')
        self.assertIsNone(self.store.claim(now=NOW + timedelta(seconds=31)))
        with self.assertRaisesRegex(CentralControlError, '^lease_lost$'):
            self.store.finish_result(task_id=task['id'], lease_token=task['lease_token'],
                                     now=NOW + timedelta(seconds=31), result={'draft_id': operation()})

    def test_budget_unknown_retains_reservation_and_settlement_is_idempotent(self):
        reservation_id = operation()
        args = dict(reservation_id=reservation_id, provider='gemini_text', amount_micros=100,
                    limit_micros=150, period='2026-10-26', now=NOW)
        self.store.reserve_budget(**args)
        self.assertEqual(self.store.reserve_budget(**args)['state'], 'reserved')
        self.store.settle_budget(reservation_id=reservation_id, actual_micros=None, uncertain=True, now=NOW)
        with self.assertRaisesRegex(CentralControlError, '^budget_exceeded$'):
            self.store.reserve_budget(**(args | {'reservation_id': operation()}))
        result = self.store.settle_budget(reservation_id=reservation_id, actual_micros=20, now=NOW)
        self.assertEqual(self.store.settle_budget(reservation_id=reservation_id, actual_micros=20, now=NOW), result)
        self.store.reserve_budget(**(args | {'reservation_id': operation()}))
        with self.assertRaisesRegex(CentralControlError, '^reservation_conflict$'):
            self.store.settle_budget(reservation_id=reservation_id, actual_micros=21, now=NOW)

    def test_atomic_dual_window_reservation_rolls_back_day_when_month_denied(self):
        args = dict(reservation_id=operation(), provider='tikhub', amount_micros=100,
                    daily_limit_micros=200, monthly_limit_micros=50, now=NOW)
        with self.assertRaisesRegex(CentralControlError, '^budget_exceeded$'):
            self.store.reserve_call_budget(**args)
        self.assertEqual(self.store.budget_state(), [])
        accepted = self.store.reserve_call_budget(**(args | {'monthly_limit_micros': 200}))
        self.assertTrue(accepted['reserved_new'])
        self.assertFalse(self.store.reserve_call_budget(**(args | {'monthly_limit_micros': 200}))['reserved_new'])
        self.assertNotEqual(accepted['daily_id'], accepted['monthly_id'])
        self.assertEqual(len(self.store.budget_state()), 2)

    def test_owner_approval_proof_matches_immutable_command_tuple(self):
        payload = {'draft_id': operation(), 'expected_revision': 2,
                   'account_id': 'account-1', 'channel_id': 'channel-1'}
        op = operation()
        receipt = self.store.enqueue_task(kind='approve_draft', payload=payload,
            operation_id=op, actor='owner:alice', now=NOW)
        proof = self.db.one('SELECT * FROM central_owner_approvals WHERE task_id=?', (receipt['task_id'],))
        self.assertEqual(proof['draft_id'], payload['draft_id'])
        self.assertEqual(proof['revision'], 2)
        self.assertEqual(proof['operation_id'], op)
        self.assertEqual(proof['actor'], 'owner:alice')
        self.assertEqual(proof['account_id'], 'account-1')
        with self.assertRaisesRegex(CentralControlError, '^invalid_task_payload$'):
            self.store.enqueue_task(kind='approve_draft', payload=payload,
                operation_id=operation(), actor='system:planner', now=NOW)

    def test_running_cancellation_is_a_checkpoint_request_and_external_result_stays_unknown(self):
        self.store.enqueue_task(kind='generate_text', payload={'topic_id': operation()},
            operation_id=operation(), now=NOW)
        task = self.store.claim(now=NOW)
        op = operation()
        request = self.store.request_cancel(task_id=task['id'], expected_revision=task['revision'],
            operation_id=op, actor='owner:alice', now=NOW)
        self.assertEqual(request['status'], 'cancel_requested')
        self.assertFalse(request['remote_cancelled'])
        self.assertEqual(self.store.request_cancel(task_id=task['id'], expected_revision=task['revision'],
            operation_id=op, actor='owner:alice', now=NOW), request)
        self.assertEqual(self.store.task(task['id'])['status'], 'running')
        self.assertEqual(self.store.task(task['id'])['cancel_requested'], 1)
        result = self.store.finish_result(task_id=task['id'], lease_token=task['lease_token'], now=NOW,
                                        error_code='lease_lost')
        self.assertEqual(result['status'], 'uncertain')
        self.assertEqual(result['error_code'], 'external_result_unknown')

    def test_queued_and_local_checkpoint_cancellation_do_not_requeue_work(self):
        receipt = self.store.enqueue_task(kind='build_topics', payload={}, operation_id=operation(), now=NOW)
        self.assertEqual(self.store.request_cancel(task_id=receipt['task_id'], expected_revision=1,
            operation_id=operation(), now=NOW)['status'], 'cancelled')
        self.assertIsNone(self.store.claim(now=NOW))
        self.store.enqueue_task(kind='build_topics', payload={}, operation_id=operation(), now=NOW)
        task = self.store.claim(now=NOW)
        self.store.request_cancel(task_id=task['id'], expected_revision=task['revision'],
            operation_id=operation(), now=NOW)
        self.assertEqual(self.store.finish_result(task_id=task['id'], lease_token=task['lease_token'], now=NOW,
            error_code='lease_lost')['status'], 'cancelled')

    def test_module_details_are_safe_persistent_and_internal_heartbeat_does_not_clear_them(self):
        details = {'lane': 'publisher', 'AUTOPOST_ENABLED': False, 'configuration_hash': 'a' * 64,
                   'manager_socket_present': True}
        self.store.heartbeat(module='publisher', status='ok', now=NOW, details=details)
        self.store.publication_guard(NOW)
        module = next(item for item in self.store.state(NOW)['modules'] if item['module'] == 'publisher')
        self.assertEqual(module['details'], details)
        for invalid in ({'api_key': 'secret'}, {'private': 'Bearer abc123'}, {'too_large': 'x' * 5000}):
            with self.assertRaisesRegex(CentralControlError, '^invalid_heartbeat$'):
                self.store.heartbeat(module='publisher', status='ok', now=NOW, details=invalid)
        self.assertNotIn('abc123', json.dumps(self.store.state(NOW)))

    def test_lane_claim_filter_preserves_publish_and_management_independence(self):
        business = self.store.enqueue_task(kind='generate_text', payload={'topic_id': operation()},
            operation_id=operation(), now=NOW)['task_id']
        publication = self.store.enqueue_task(kind='publish_inventory', payload={},
            operation_id=operation(), now=NOW)['task_id']
        management = self.store.enqueue_task(kind='connection_test', payload={},
            operation_id=operation(), now=NOW)['task_id']
        self.assertEqual(self.store.claim(now=NOW, kinds={'publish_inventory'})['id'], publication)
        self.assertEqual(self.store.claim(now=NOW, kinds={'connection_test'})['id'], management)
        self.assertEqual(self.store.claim(now=NOW, kinds={'generate_text'})['id'], business)
        for invalid in ([], 'generate_text', ['sql); DROP TABLE anything;--']):
            with self.assertRaisesRegex(CentralControlError, '^invalid_task_kind$'):
                self.store.claim(now=NOW, kinds=invalid)

    def test_disallowed_tasks_secret_payloads_and_service_shell_inputs_rejected(self):
        for kind, payload in (('shell', {'action': 'anything'}), ('generate_text', {'api_key': 'no'}),
                              ('service_action', {'module': 'publisher', 'action': 'rm -rf /'})):
            with self.assertRaises(CentralControlError):
                self.store.enqueue_task(kind=kind, payload=payload, operation_id=operation(), now=NOW)
        with self.assertRaisesRegex(CentralControlError, '^invalid_actor$'):
            self.store.set_switch(module='global', paused=False, expected_revision=1,
                operation_id=operation(), actor='Bearer secret', now=NOW)


class CentralControlRestartConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.url = 'sqlite:///' + str(Path(self.folder.name) / 'central.sqlite')
        self.db = Database(self.url)
        self.store = Store(self.db)
        self.store.initialize_local()
        self.addCleanup(lambda: self.db.close() if self.db else None)

    def run_parallel(self, action):
        barrier = threading.Barrier(2)
        def work(index):
            db = Database(self.url)
            try:
                barrier.wait(timeout=5)
                try:
                    return action(Store(db), index)
                except CentralControlError as exc:
                    return exc.code
            finally:
                db.close()
        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(work, (0, 1)))

    def test_concurrent_identical_operations_return_one_receipt(self):
        op = operation()
        results = self.run_parallel(lambda store, _: store.enqueue_diagnostic(operation_id=op, now=NOW))
        self.assertEqual(results[0], results[1])
        self.assertEqual(len(self.store.state(NOW)['tasks']), 1)
        self.assertEqual(len(self.store.events()['events']), 1)

    def test_concurrent_cas_conflict_is_explicit_and_only_one_write_wins(self):
        results = self.run_parallel(lambda store, _: store.set_publication(
            paused=False, expected_revision=1, operation_id=operation(), now=NOW))
        self.assertEqual(sum(isinstance(r, dict) for r in results), 1)
        self.assertIn('revision_conflict', results)
        self.assertEqual(self.store.state(NOW)['publication']['revision'], 2)

    def test_concurrent_workers_claim_one_task_only(self):
        self.store.enqueue_diagnostic(operation_id=operation(), now=NOW)
        results = self.run_parallel(lambda store, _: store.claim(now=NOW))
        self.assertEqual(sum(isinstance(r, dict) for r in results), 1)
        self.assertIn(None, results)
        self.assertEqual(self.store.state(NOW)['tasks'][0]['attempt'], 1)

    def test_concurrent_budget_reservations_cannot_spend_same_balance_twice(self):
        results = self.run_parallel(lambda store, _: store.reserve_call_budget(
            reservation_id=operation(), provider='tikhub', amount_micros=80,
            daily_limit_micros=100, monthly_limit_micros=100, now=NOW))
        self.assertEqual(sum(isinstance(result, dict) for result in results), 1)
        self.assertIn('budget_exceeded', results)
        self.assertEqual(len(self.store.budget_state()), 2)
        self.assertTrue(all(row['reserved_micros'] == 80 for row in self.store.budget_state()))

    def test_restart_keeps_task_and_recovery_fences_late_completion(self):
        self.store.enqueue_diagnostic(operation_id=operation(), now=NOW)
        old = self.store.claim(now=NOW)
        self.db.close()
        self.db = Database(self.url)
        self.store = Store(self.db)
        self.assertIsNone(self.store.claim(now=NOW + timedelta(seconds=29)))
        new = self.store.claim(now=NOW + timedelta(seconds=31))
        self.assertEqual(new['id'], old['id'])
        self.assertEqual(new['attempt'], 2)
        with self.assertRaisesRegex(CentralControlError, '^lease_lost$'):
            self.store.finish(task_id=old['id'], lease_token=old['lease_token'], now=NOW + timedelta(seconds=31))
        self.assertEqual(self.store.finish(task_id=new['id'], lease_token=new['lease_token'], now=NOW + timedelta(seconds=31))['status'], 'succeeded')


class CentralInstallContractTests(unittest.TestCase):
    def test_explicit_install_contains_portable_schema_and_separate_private_roles(self):
        install = (ROOT / 'sql/central-control-install.sql').read_text()
        self.assertIn((ROOT / 'xautoposter/central_control_schema.sql').read_text(), install)
        self.assertNotIn('SECURITY DEFINER', install)
        self.assertNotIn('GRANT DELETE', install)
        self.assertNotIn('CREATE EXTENSION', install)
        self.assertIn('rolcanlogin OR rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls', install)
        self.assertIn("rolname IN ('anon','authenticated')", install)
        self.assertEqual(install.count('FORCE ROW LEVEL SECURITY;'), 15)  # eleven FORCE + four NO FORCE for safe rerun
        self.assertIn('UPDATE(observed_revision,observed_paused,observed_at,event_seq)', install)
        self.assertIn('UPDATE(revision,desired_paused,updated_at,event_seq)', install)


if __name__ == '__main__':
    unittest.main()
