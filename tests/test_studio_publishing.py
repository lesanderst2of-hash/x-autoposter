"""Real source/owner validation and isolated central delivery, all providers offline."""
import copy
import json
import os
import unittest
import uuid
from datetime import timedelta
from unittest.mock import patch

import test_manual_publication as manual_fixture
from test_system import NOW
from xautoposter.central_config import DEFAULT_CONFIG
from xautoposter.central_content import Store as ContentStore
from xautoposter.central_control import CentralControlError, Store, request_hash
from xautoposter.central_planner import plan
from xautoposter.central_runtime import CentralSubmissionBlocked, require_new_submission
from xautoposter.central_workflow import Workflow, WorkflowError
from xautoposter.ai import BudgetExceeded
from xautoposter.content_workbench import encoded, sha
from xautoposter.demo import FixtureBuffer
from xautoposter.publication import publication_for
from xautoposter.scheduling import slots_between
from xautoposter.studio_publishing import enqueue_confirmed, inventory_id, mark_transport_start, require_http_intent, task_proof
from xautoposter.util import digest, iso, parse_date


class StudioBuffer(FixtureBuffer):
    channel = '0123456789abcdef01234567'
    _x_account_id = '1234567890'

    def __init__(self, db):
        super().__init__()
        self.db, self.inputs = db, []

    def channel_info(self, now):
        return {'id': self.channel, 'isQueuePaused': self.paused,
                'isDisconnected': False, 'isLocked': False, 'serviceId': self._x_account_id}

    def create(self, post, due, now, *, immediate=False):
        value = {'channelId': self.channel, 'text': publication_for(post)['text'], 'assets': [],
                 'needsApproval': False, 'saveToDraft': False, 'aiAssisted': True,
                 'schedulingType': 'automatic', 'mode': 'shareNow' if immediate else 'customScheduled'}
        if not immediate:
            value['dueAt'] = iso(due)
        require_new_submission(self.db, now, submission_context=self.central_submission_context,
                               mutation_kind='publish_studio', mutation_input=value)
        mark_transport_start(self.db, self.central_submission_context, now)
        self.inputs.append(value)
        return super().create(post, due, now)

    def share_now(self, post, now):
        return {**self.create(post, now, now, immediate=True), '_immediate_delay_seconds': 0, 'shareMode': 'shareNow'}


class StudioPublishingTests(unittest.TestCase):
    insert_request = manual_fixture.ManualPublicationTests.insert_request

    def setUp(self):
        manual_fixture.ManualPublicationTests.setUp(self)
        self.db.execute('PRAGMA synchronous=OFF')
        self.control = Store(self.db)
        self.control.initialize_local()
        ContentStore(self.db).initialize_local()
        self.central = copy.deepcopy(DEFAULT_CONFIG)
        self.central['automation']['publication_scope'] = 'studio_only'
        self.central['postbox']['enabled'] = True
        before = NOW - timedelta(seconds=1)
        self.control.set_config(value=self.central, expected_version=1, operation_id=str(uuid.uuid4()), now=before)
        self.control.apply_config(version=2, now=before)
        self.control.set_switch(module='global', paused=False, expected_revision=1,
                                operation_id=str(uuid.uuid4()), now=before)
        self.control.set_switch(module='postbox', paused=False, expected_revision=1,
                                operation_id=str(uuid.uuid4()), now=before)
        self.control.set_publication(paused=False, expected_revision=1, operation_id=str(uuid.uuid4()), now=before)
        self.publisher = StudioBuffer(self.db)
        self.pipe.publisher = self.publisher
        self.pipe.clock = lambda: NOW
        self.cfg['schedule'].update(mode='random_daily', random_seed='a'*64, daily_target=10,
                                    minimum_gap_minutes=45, lookahead_hours=24)
        self.workflow = Workflow(self.control, pipeline=self.pipe, clock=lambda: NOW,
            environ={'AUTOPOST_ENABLED': 'true', 'CONTENT_MANUAL_PUBLICATION_ENABLED': 'true'})
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, {'CENTRAL_CONTROL_ENABLED': 'true'}).start()
        self.mode('random_queue')
        self.old_id = str(uuid.uuid4())
        self.db.execute('INSERT INTO topics(id,label,created_at) VALUES(?,?,?)', ('old:inventory', 'old fixture', iso(NOW)))
        self.db.execute('INSERT INTO posts(id,topic_id,text,text_hash,evidence_json,quality_score,value_score,'
                        'generated_at,expires_at,status,run_id,updated_at) VALUES(?,?,?,?,?,90,90,?,?,\'ready\',?,?)',
                        (self.old_id, 'old:inventory', 'old unpublished fixture', digest('old unpublished fixture'),
                         '{}', iso(NOW), iso(NOW + timedelta(days=1)), 'old-run', iso(NOW)))
        self.old_before = self.db.one('SELECT * FROM posts WHERE id=?', (self.old_id,))

    def mode(self, mode):
        self.payload.update(version=2, delivery_mode=mode)
        preview_hash = sha(encoded(self.payload))
        confirm = {'operation_id': self.request_id, 'draft_id': self.draft_id, 'expected_revision': 1,
                   'preview_hash': preview_hash, 'confirm_until': self.payload['confirm_until'],
                   'text': self.payload['text'], 'account_id': self.publisher._x_account_id, 'delivery_mode': mode}
        self.db.execute('UPDATE studio_publications SET payload_json=?,preview_hash=?,request_hash=? WHERE id=?',
                        (encoded(self.payload), preview_hash, request_hash(confirm), self.request_id))

    def command(self):
        self.assertEqual(enqueue_confirmed(self.control, NOW, 2), 1)
        self.assertEqual(enqueue_confirmed(self.control, NOW, 2), 0)
        return self.control.claim(now=NOW, lease_seconds=300, kinds=['publish_studio'])

    def assert_old_untouched(self):
        self.assertEqual(self.db.one('SELECT * FROM posts WHERE id=?', (self.old_id,)), self.old_before)

    def test_immediate_is_one_exact_post_and_replay_never_creates_again(self):
        self.mode('publish_now')
        task = self.command()
        result = self.workflow.execute(task)
        self.assertEqual(result['status'], 'queued')
        self.assertEqual(result['delivery_mode'], 'publish_now')
        self.assertEqual(self.publisher.inputs[0]['mode'], 'shareNow')
        self.assertNotIn('dueAt', self.publisher.inputs[0])
        self.assertEqual(self.publisher.create_calls, 1)
        self.assertEqual(self.workflow.execute(task)['buffer_mutations'], 0)
        self.assertEqual(self.publisher.create_calls, 1)
        self.assert_old_untouched()

    def test_random_uses_original_slots_and_isolates_old_ready(self):
        slots = slots_between(NOW, self.cfg, [])
        result = self.workflow.execute(self.command())
        self.assertEqual(result['status'], 'queued', result)
        self.assertEqual(result['delivery_mode'], 'random_queue')
        self.assertIn(parse_date(result['due_at']), slots)
        self.assertEqual(self.publisher.inputs[0]['mode'], 'customScheduled')
        self.assertGreater(parse_date(result['due_at']), NOW)
        self.assertEqual(self.publisher.create_calls, 1)
        self.assert_old_untouched()

    def test_planner_keeps_postbox_sync_but_never_all_inventory(self):
        report = plan(self.control, clock=lambda: NOW)
        kinds = {r['kind'] for r in self.db.rows('SELECT kind FROM central_tasks')}
        self.assertEqual(kinds, {'sync_postbox', 'publish_studio'})
        self.assertEqual(report['enqueued'], 2)
        self.assertEqual(plan(self.control, clock=lambda: NOW)['enqueued'], 0)
        self.assert_old_untouched()

    def test_new_scope_never_revives_v1_or_pre_activation_request(self):
        self.db.execute('UPDATE studio_publications SET created_at=?', (iso(NOW - timedelta(seconds=2)),))
        self.assertEqual(enqueue_confirmed(self.control, NOW, 2), 0)
        self.assertEqual(self.db.one('SELECT status FROM studio_publications')['status'], 'rejected')
        self.db.execute("UPDATE studio_publications SET status='requested',result_json='{}'")
        self.db.execute('UPDATE studio_publications SET created_at=?', (iso(NOW),))
        self.payload.pop('delivery_mode')
        self.payload['version'] = 1
        self.db.execute('UPDATE studio_publications SET payload_json=?,preview_hash=?',
                        (encoded(self.payload), sha(encoded(self.payload))))
        self.assertEqual(enqueue_confirmed(self.control, NOW, 2), 0)
        self.assertEqual(self.publisher.create_calls, 0)

    def test_confirmed_mode_swap_or_request_hash_tamper_is_rejected(self):
        task = self.command()
        changed = {**self.payload, 'delivery_mode': 'publish_now'}
        self.db.execute('UPDATE studio_publications SET payload_json=?,preview_hash=?',
                        (encoded(changed), sha(encoded(changed))))
        with self.assertRaisesRegex(WorkflowError, 'content_rejected'):
            self.workflow.execute(task)
        self.assertEqual(self.publisher.create_calls, 0)
        self.assert_old_untouched()

    def test_pause_and_expired_evidence_do_not_send(self):
        task = self.command()
        self.db.set_paused(True, 'fixture pause', NOW)
        with self.assertRaisesRegex(WorkflowError, 'module_paused'):
            self.workflow.execute(task)
        self.db.set_paused(False, 'fixture resume', NOW)
        self.db.execute('UPDATE studio_briefs SET expires_at=?', (iso(NOW - timedelta(seconds=1)),))
        with self.assertRaisesRegex(WorkflowError, 'content_rejected'):
            self.workflow.execute(task)
        self.assertEqual(self.publisher.create_calls, 0)
        self.assert_old_untouched()

    def test_unknown_immediate_never_retries(self):
        self.mode('publish_now')
        self.publisher.mode = 'timeout_accepted'
        task = self.command()
        for _ in range(2):
            with self.assertRaises(WorkflowError) as error:
                self.workflow.execute(task)
            self.assertTrue(error.exception.uncertain)
        self.assertEqual(self.publisher.create_calls, 1)
        self.assertEqual(self.db.one('SELECT status FROM posts WHERE id=?', (inventory_id(self.request_id),))['status'], 'uncertain')
        self.assert_old_untouched()

    def test_final_http_gate_rejects_text_target_mode_and_other_id(self):
        self.mode('publish_now')
        task = self.command()
        seen = []
        real_create = self.publisher.create
        def intercept(post, due, now, *, immediate=False):
            valid = {'channelId': self.publisher.channel, 'text': publication_for(post)['text'], 'assets': [],
                     'needsApproval': False, 'saveToDraft': False, 'aiAssisted': True,
                     'schedulingType': 'automatic', 'mode': 'shareNow'}
            for change in ({'text': 'unconfirmed'}, {'channelId': 'other-channel'},
                           {'mode': 'customScheduled', 'dueAt': iso(NOW + timedelta(minutes=10))},
                           {'id': 'other-remote'}):
                with self.assertRaises(WorkflowError):
                    require_http_intent(self.db, task, NOW, {**valid, **change})
                seen.append(change)
            return real_create(post, due, now, immediate=immediate)
        self.publisher.create = intercept
        self.workflow.execute(task)
        self.assertEqual(len(seen), 4)
        self.assertEqual(self.publisher.create_calls, 1)

    def test_owner_operation_or_lease_mismatch_blocks_before_provider(self):
        task = self.command()
        bad = {**task, 'lease_token': str(uuid.uuid4())}
        with self.assertRaisesRegex(WorkflowError, 'lease_lost'):
            task_proof(self.db, bad, NOW)
        self.db.execute("UPDATE central_audit SET actor='other-owner' WHERE target_id=?", (task['id'],))
        with self.assertRaisesRegex(WorkflowError, 'content_rejected'):
            self.workflow.execute(task)
        self.assertEqual(self.publisher.create_calls, 0)

    def test_stale_all_inventory_and_publish_now_tasks_are_blocked(self):
        for kind, payload in [('publish_inventory', {}), ('publish_now', {'post_id': self.old_id})]:
            self.control.enqueue_task(kind=kind, payload=payload, operation_id=str(uuid.uuid4()),
                config_version=2, max_attempts=1, actor='owner@example.com', now=NOW)
            task = self.control.claim(now=NOW, lease_seconds=300, kinds=[kind])
            with self.assertRaisesRegex(WorkflowError, 'module_paused'):
                self.workflow.execute(task)
            with self.assertRaises(CentralSubmissionBlocked):
                require_new_submission(self.db, NOW, submission_context={k: task[k] for k in ('lease_token',)}
                                       | {'task_id': task['id']}, mutation_kind=kind)
        self.assertEqual(self.publisher.create_calls, 0)
        self.assert_old_untouched()

    def test_new_task_cannot_be_fabricated_for_unconfirmed_inventory(self):
        task = self.command()
        self.db.execute('UPDATE studio_publications SET owner_sub=?', ('another-owner',))
        with self.assertRaisesRegex(WorkflowError, 'content_rejected'):
            self.workflow.execute(task)
        self.assertEqual(self.publisher.create_calls, 0)

    def finish(self, task, result=None, error_code=None, now=NOW):
        return self.control.finish_result(task_id=task['id'], lease_token=task['lease_token'],
                                          now=now, result=result, error_code=error_code)

    def test_no_slot_defers_same_operation_then_next_lease_sends_one(self):
        task = self.command()
        with patch('xautoposter.pipeline.slots_between', return_value=[]):
            result = self.workflow.execute(task)
        self.assertEqual(result['status'], 'deferred')
        finished = self.finish(task, result)
        self.assertEqual(finished['status'], 'queued')
        self.assertEqual(self.publisher.create_calls, 0)
        self.assertIsNone(self.control.claim(now=NOW + timedelta(minutes=59), kinds=['publish_studio']))
        later = NOW + timedelta(hours=1)
        self.workflow.clock = self.pipe.clock = lambda: later
        resumed = self.control.claim(now=later, lease_seconds=300, kinds=['publish_studio'])
        self.assertEqual(resumed['id'], task['id'])
        self.assertEqual(resumed['attempt'], 2)
        with patch('xautoposter.pipeline.slots_between', return_value=[later + timedelta(minutes=20)]):
            result = self.workflow.execute(resumed)
        self.assertEqual(result['status'], 'queued')
        self.finish(resumed, result, now=later)
        self.assertEqual(self.publisher.create_calls, 1)
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM central_operations WHERE kind='enqueue_task'")['n'], 1)
        self.assert_old_untouched()

    def test_local_budget_before_http_is_deferred_not_lost(self):
        task = self.command()
        with patch.object(self.publisher, 'create', side_effect=BudgetExceeded()):
            result = self.workflow.execute(task)
        self.assertEqual(result['status'], 'deferred')
        self.assertEqual(self.finish(task, result)['status'], 'queued')
        receipt = json.loads(self.db.one('SELECT result_json FROM studio_publications')['result_json'])
        self.assertEqual(receipt['status'], 'deferred')
        self.assertEqual(receipt['task_status'], 'queued')
        self.assertEqual(self.publisher.create_calls, 0)

    def test_failed_config_after_ready_is_visible_and_allows_new_revision(self):
        task = self.command()
        with patch('xautoposter.pipeline.slots_between', return_value=[]):
            result = self.workflow.execute(task)
        self.finish(task, result)
        later = NOW + timedelta(hours=1)
        self.control.set_config(value=self.central, expected_version=2, operation_id=str(uuid.uuid4()), now=later)
        self.control.apply_config(version=3, now=later)
        task = self.control.claim(now=later, lease_seconds=300, kinds=['publish_studio'])
        self.workflow.clock = lambda: later
        with self.assertRaisesRegex(WorkflowError, 'configuration_not_applied'):
            self.workflow.execute(task)
        self.finish(task, error_code='configuration_not_applied', now=later)
        request = self.db.one('SELECT * FROM studio_publications')
        self.assertEqual(request['status'], 'rejected')
        self.assertEqual(json.loads(request['result_json'])['error_code'], 'configuration_not_applied')
        self.assertEqual(self.store.current(self.draft_id)['status'], 'editing')
        saved = self.store.save(brief_id=self.brief['id'], draft_id=self.draft_id, expected_revision=1,
            body=self.body + '先核对原文。', claims=self.claims, producer='chatgpt',
            operation_id=str(uuid.uuid4()), now=later, selection=self.selection)
        self.assertEqual(saved['revision'], 2)
        self.assert_old_untouched()

    def test_unknown_task_receipt_is_visible_and_draft_stays_locked(self):
        self.mode('publish_now')
        self.publisher.mode = 'timeout_accepted'
        task = self.command()
        with self.assertRaises(WorkflowError):
            self.workflow.execute(task)
        self.finish(task, error_code='external_result_unknown')
        receipt = json.loads(self.db.one('SELECT result_json FROM studio_publications')['result_json'])
        self.assertEqual(receipt['status'], 'uncertain')
        self.assertEqual(receipt['task_status'], 'uncertain')
        self.assertEqual(self.store.current(self.draft_id)['status'], 'approved')
        self.assertEqual(enqueue_confirmed(self.control, NOW + timedelta(hours=1), 2), 0)
        self.assertEqual(self.publisher.create_calls, 1)

    def test_expired_lease_has_unknown_receipt_and_cannot_resend(self):
        task = self.command()
        with patch('xautoposter.pipeline.slots_between', return_value=[]):
            self.workflow.execute(task)
        later = NOW + timedelta(minutes=6)
        self.assertEqual(self.control.recover_expired(later), 1)
        receipt = json.loads(self.db.one('SELECT result_json FROM studio_publications')['result_json'])
        self.assertEqual(receipt['status'], 'uncertain')
        self.assertEqual(receipt['task_status'], 'uncertain')
        self.assertTrue(receipt['requires_reconciliation'])
        self.assertFalse(receipt['requires_new_confirmation'])
        self.assertEqual(self.store.current(self.draft_id)['status'], 'approved')
        self.assertEqual(enqueue_confirmed(self.control, later, 2), 0)
        self.assertIsNone(self.control.claim(now=later, kinds=['publish_studio']))
        self.assertEqual(self.publisher.create_calls, 0)
        self.assert_old_untouched()

    def assert_generic_cancellation_rejected(self, task):
        tables = ('central_tasks', 'central_operations', 'central_audit', 'central_events',
                  'studio_publications', 'studio_drafts', 'posts')
        before = {table: self.db.rows('SELECT * FROM ' + table) for table in tables}
        for method in (self.control.cancel_task, self.control.request_cancel):
            with self.assertRaisesRegex(CentralControlError, 'task_not_cancellable'):
                method(task_id=task['id'], expected_revision=task['revision'],
                       operation_id=str(uuid.uuid4()), now=NOW)
            self.assertEqual({table: self.db.rows('SELECT * FROM ' + table) for table in tables}, before)

    def test_generic_cancellation_of_deferred_studio_is_rejected_without_change(self):
        task = self.command()
        with patch('xautoposter.pipeline.slots_between', return_value=[]):
            result = self.workflow.execute(task)
        self.finish(task, result)
        queued = self.control.task(task['id'])
        self.assert_generic_cancellation_rejected(queued)
        self.assertEqual(self.store.current(self.draft_id)['status'], 'approved')
        self.assert_old_untouched()

    def test_generic_cancellation_of_running_studio_after_http_is_rejected(self):
        task = self.command()
        with patch('xautoposter.pipeline.slots_between', return_value=[]):
            self.workflow.execute(task)
        mark_transport_start(self.db, {'task_id': task['id']}, NOW)
        self.assert_generic_cancellation_rejected(task)
        self.assertEqual(self.store.current(self.draft_id)['status'], 'approved')
        self.assertEqual(enqueue_confirmed(self.control, NOW, 2), 0)

    def test_receipt_storage_failure_after_http_is_unknown_and_never_retried(self):
        self.mode('publish_now')
        task = self.command()
        with patch.object(self.pipe, 'apply_remote', side_effect=RuntimeError('fixture write failure')):
            with self.assertRaises(WorkflowError) as error:
                self.workflow.execute(task)
        self.assertTrue(error.exception.uncertain)
        self.finish(task, error_code='external_result_unknown')
        self.assertEqual(self.publisher.create_calls, 1)
        self.assertEqual(self.db.one('SELECT status FROM posts WHERE id=?',
                         (inventory_id(self.request_id),))['status'], 'uncertain')
        self.assertEqual(self.store.current(self.draft_id)['status'], 'approved')
        self.assertEqual(enqueue_confirmed(self.control, NOW + timedelta(hours=1), 2), 0)
