"""Offline end-to-end provider contracts through jobs, budgets and original inventory."""
import copy
from datetime import timedelta
import json
from pathlib import Path
from unittest.mock import patch
import uuid

from test_system import Base, NOW
from sqlite_fixtures import fixture_database, restore_fixture_durability
from xautoposter.central_config import DEFAULT_CONFIG
from xautoposter.central_control import Store
from xautoposter.central_content import Store as ContentStore
from xautoposter.central_worker import tick
from xautoposter.central_workflow import Workflow, CallBudget, WorkflowError
from xautoposter.gemini import validate_draft
from xautoposter.util import iso


def op():
    return str(uuid.uuid4())


class CentralWorkflowTests(Base):
    # This class already used OFF/MEMORY for its single-connection job contracts.
    # Apply the same settings before Base creates and seeds the schema as well.
    database_factory = staticmethod(fixture_database)

    def setUp(self):
        super().setUp()
        self.control = Store(self.db)
        self.control.initialize_local()
        self.content = ContentStore(self.db)
        self.content.initialize_local()
        self.cfg = copy.deepcopy(DEFAULT_CONFIG)
        self.cfg['gemini'].update(enabled=True, text_model='fixture-text', audit_model='fixture-audit')
        self.cfg['budget'].update(daily_micros=1000000, monthly_micros=10000000, per_call_micros=100000)
        for model in ('fixture-text', 'fixture-audit'):
            self.cfg['gemini']['rates'][model] = {'model': model, 'version': 'fixture-v1',
                'checked_at': '2026-10-26', 'input_usd_per_million': 1,
                'output_usd_per_million': 2, 'max_call_usd': 0.05}
        self.control.set_config(value=self.cfg, expected_version=1, operation_id=op(), now=NOW)
        self.control.apply_config(version=2, now=NOW)
        self.control.set_switch(module='global', paused=False, expected_revision=1, operation_id=op(), now=NOW)
        self.environ = {'GEMINI_API_KEY': 'fixture-only', 'BUFFER_X_ACCOUNT_ID': 'fixture',
                        'BUFFER_CHANNEL_ID': 'fixture', 'AUTOPOST_ENABLED': 'true'}
        self.buffer.channel = 'fixture'
        self.buffer._x_account_id = 'fixture'
        self.workflow = Workflow(self.control, clock=lambda: NOW, environ=self.environ,
            pipeline=self.pipeline, config_path=str(Path(self.temp.name) / 'central.json'))
        self.content.put_sources([{'platform': 'zhihu', 'external_id': '1',
            'url': 'https://www.zhihu.com/question/1', 'title': '测试资料',
            'body': '测试资料提到，这项变化需要继续观察，不能据此推断结果。',
            'published_at': iso(NOW), 'metrics': {}}], NOW)
        self.content.put_topic('central:event', '主题', {'source_ids': ['zhihu:1'], 'writable': True}, NOW)
        self.evidence = self.content.freeze_evidence('central:event', 1, ['zhihu:1'], NOW)

    def task(self, kind, payload=None):
        receipt = self.control.enqueue_task(kind=kind, payload=payload or {}, operation_id=op(),
            config_version=self.control.config_state()['applied_version'], actor='owner@example.com', now=NOW)
        task = self.control.claim(now=NOW, lease_seconds=300)
        self.assertEqual(task['id'], receipt['task_id'])
        return task

    def draft(self):
        from xautoposter.central_workflow import gemini_evidence, legacy_claims
        draft = validate_draft({'body': '这项变化需要继续观察。', 'hashtags': ['#观察'],
            'claims': [{'statement': '这项变化需要继续观察', 'source_ids': ['zhihu:1'],
                        'quotes': [{'source_id': 'zhihu:1', 'text': '这项变化需要继续观察'}]}],
            'uncertainties': [], 'image_prompt': '', 'content_type': 'hotspot_explainer'},
            gemini_evidence(self.evidence), self.cfg['gemini'])
        return self.content.save_draft(evidence_id=self.evidence['id'], body=draft['body'],
            hashtags=draft['hashtags'], claims=legacy_claims(draft), config_hash='a'*64,
            now=NOW, generation=draft)

    def test_paid_operation_reserves_day_and_month_once_and_keeps_unknown(self):
        task = self.task('generate_text', {'evidence_id': self.evidence['id']})
        budget = CallBudget(self.control, self.cfg, task, provider='gemini_text', guard=lambda: None, clock=lambda: NOW)
        self.assertTrue(budget.reserve(task['id'], 'gemini_text', 0.05))
        budget.unknown(task['id'], 'timeout')
        with self.assertRaisesRegex(WorkflowError, 'external_result_unknown'):
            budget.reserve(task['id'], 'gemini_text', 0.05)
        self.assertEqual(len(self.control.budget_state()), 2)
        self.assertTrue(all(r['state'] == 'uncertain' for r in self.control.budget_state()))

    def test_detail_supplement_cannot_silently_switch_question_to_same_number_answer(self):
        self.cfg['tikhub']['enabled'] = True
        self.cfg['tikhub']['platforms']['zhihu']['enabled'] = True
        self.control.set_config(value=self.cfg, expected_version=2, operation_id=op(), now=NOW)
        self.control.apply_config(version=3, now=NOW)
        self.environ['TIKHUB_API_KEY'] = 'fixture-only'
        self.workflow.tikhub_factory = lambda *a, **k: self.fail('Wrong resource must be rejected before provider setup')
        task = self.task('collect_tikhub', {'platform': 'zhihu', 'source_id': 'zhihu:1',
            'mode': 'detail', 'query': '1', 'options': {'detail_type': 'answer'}})
        with self.assertRaisesRegex(WorkflowError, 'content_rejected'):
            self.workflow.execute(task)
        self.assertEqual(self.control.budget_state(), [])

    def test_provider_budget_cannot_exceed_owner_cap(self):
        task = self.task('generate_text')
        budget = CallBudget(self.control, self.cfg, task, provider='gemini_text', guard=lambda: None, clock=lambda: NOW)
        with self.assertRaisesRegex(WorkflowError, 'budget_exceeded'):
            budget.reserve(task['id'], 'gemini_text', 0.11)
        self.assertEqual(self.control.budget_state(), [])

    def test_emergency_stop_blocks_even_previously_claimed_paid_job(self):
        task = self.task('generate_text', {'evidence_id': self.evidence['id']})
        self.control.set_switch(module='global', paused=True, expected_revision=2, operation_id=op(), now=NOW)
        self.workflow.gemini_factory = lambda *a, **k: self.fail('client should not be constructed')
        with self.assertRaisesRegex(WorkflowError, 'module_paused'):
            self.workflow.execute(task)
        self.assertEqual(self.control.budget_state(), [])

    def test_config_pending_blocks_stale_task(self):
        task = self.task('generate_text', {'evidence_id': self.evidence['id']})
        self.control.set_config(value=self.cfg, expected_version=2, operation_id=op(), now=NOW)
        with self.assertRaisesRegex(WorkflowError, 'configuration_not_applied'):
            self.workflow.execute(task)

    def test_owner_edit_is_new_revision_and_stale_approval_is_refused(self):
        row = self.draft()
        task = self.task('edit_draft', {'draft_id': row['id'], 'expected_revision': 1,
                                      'body': '这项变化需要继续观察。暂不作确定判断。'})
        result = self.workflow.execute(task)
        self.assertEqual(result['revision'], 2)
        self.control.finish_result(task_id=task['id'], lease_token=task['lease_token'], now=NOW, result=result)
        task = self.task('approve_draft', {'draft_id': row['id'], 'expected_revision': 1,
                                         'account_id': 'fixture', 'channel_id': 'fixture'})
        with self.assertRaisesRegex(WorkflowError, 'content_rejected'):
            self.workflow.execute(task)

    def test_independent_audit_then_owner_approval_then_original_random_publisher(self):
        row = self.draft()
        class AuditClient:
            def __init__(inner, *a, budget, **kw):
                inner.budget = budget
            def audit(inner, draft, evidence, operation_id):
                inner.budget.reserve(operation_id, 'gemini_audit', 0.05)
                inner.budget.settle(operation_id, 0.0002, {'input_tokens': 100, 'output_tokens': 50})
                return {'passed': True, 'cost_status': 'confirmed', 'cost_usd': 0.0002}
        self.workflow.gemini_factory = AuditClient
        task = self.task('audit_text', {'draft_id': row['id'], 'expected_revision': 1})
        result = self.workflow.execute(task)
        self.assertTrue(result['passed'])
        self.control.finish_result(task_id=task['id'], lease_token=task['lease_token'], now=NOW, result=result)
        task = self.task('approve_draft', {'draft_id': row['id'], 'expected_revision': 1,
                                         'account_id': 'fixture', 'channel_id': 'fixture'})
        result = self.workflow.execute(task)
        self.assertEqual(result['status'], 'ready')
        self.control.finish_result(task_id=task['id'], lease_token=task['lease_token'], now=NOW, result=result)
        self.control.set_publication(paused=False, expected_revision=1, operation_id=op(), now=NOW)
        task = self.task('publish_inventory')
        result = self.workflow.execute(task)
        self.assertEqual(result['submitted'], 1)
        self.assertEqual(len(self.db.posts(['queued'])), 1)
        self.assertEqual(self.ai.calls, 0)

    def test_cancel_requested_or_lost_lease_cannot_start_call(self):
        task = self.task('generate_text', {'evidence_id': self.evidence['id']})
        self.db.execute('UPDATE central_tasks SET cancel_requested=1 WHERE id=?', (task['id'],))
        with self.assertRaisesRegex(WorkflowError, 'lease_lost'):
            self.workflow.execute(task)

    def test_tick_records_real_handler_result_and_no_raw_exception(self):
        class Failing:
            def execute(inner, task):
                raise RuntimeError('private credentials should never be recorded')
        receipt = self.control.enqueue_task(kind='build_topics', payload={}, operation_id=op(), now=NOW)
        result = tick(self.control, clock=lambda: NOW, workflow=Failing())
        self.assertEqual(result['completed'][0]['status'], 'failed')
        saved = self.control.task(receipt['task_id'])
        self.assertEqual(saved['error_code'], 'task_failed')
        self.assertNotIn('private', str(saved))

    def test_readonly_reconcile_is_independent_of_generation_and_does_not_submit(self):
        self.seed(1)
        task = self.task('reconcile')
        result = self.workflow.execute(task)
        self.assertEqual(result['submissions'], 0)
        self.assertEqual(len(self.db.posts(['ready'])), 1)
        self.assertEqual(self.ai.calls, 0)


class PostboxWorkflowWiringTests(Base):
    """Real job/approval/inventory wiring with local Git and publisher fixtures."""
    database_factory = staticmethod(fixture_database)

    def setUp(self):
        super().setUp()
        from test_github_postbox import GitFixture, NOW as POSTBOX_NOW
        self.now = POSTBOX_NOW
        self.control = Store(self.db)
        self.control.initialize_local()
        ContentStore(self.db).initialize_local()
        self.central_cfg = copy.deepcopy(DEFAULT_CONFIG)
        self.central_cfg['postbox'].update(enabled=True, auto_accept=False, cleanup_after_upload=False,
                                          interval_seconds=120)
        self.control.set_config(value=self.central_cfg, expected_version=1, operation_id=op(),
                                actor='owner@example.com', now=self.now)
        self.control.apply_config(version=2, now=self.now)
        self.version = 2
        for module in ('global', 'postbox'):
            self.control.set_switch(module=module, paused=False, expected_revision=1,
                                    operation_id=op(), now=self.now)
        self.cfg['schedule'].update(mode='random_daily', random_seed='a' * 64,
                                    daily_target=15, lookahead_hours=24, max_per_run=1)
        self.snapshot_calls = []
        self.snapshot_account = '123456789'
        original_snapshot = self.buffer.snapshot
        def snapshot(now, since):
            self.snapshot_calls.append((now, since))
            result = original_snapshot(now, since)
            self.buffer._x_account_id = self.snapshot_account
            return result
        self.buffer.snapshot = snapshot
        self.buffer.channel_info = lambda *_: self.fail('Postbox polling must not spend Buffer requests')
        self.buffer._x_account_id = None
        self.git = GitFixture()
        self.config_path = (Path(self.temp.name) / 'applied-central.json').resolve()
        self.write_snapshot()
        self.environment = {'CENTRAL_CONTROL_ENABLED': 'true', 'AUTOPOST_ENABLED': 'true',
                            'GITHUB_POSTBOX_READ_TOKEN': 'fixture-read',
                            'CENTRAL_POSTBOX_TARGET_JSON': json.dumps(
                                {'account_id': '123456789', 'channel_id': self.buffer.channel}),
                            'BUFFER_X_ACCOUNT_ID': 'untrusted-environment-account'}
        self.workflow = Workflow(self.control, clock=lambda: self.now, environ=self.environment,
            pipeline=self.pipeline, config_path=self.config_path,
            gemini_factory=lambda *_a, **_k: self.fail('No paid model is allowed'),
            tikhub_factory=lambda *_a, **_k: self.fail('No collection provider is allowed'))
        context = patch.dict('os.environ', {'CENTRAL_CONTROL_ENABLED': 'true'})
        context.start()
        self.addCleanup(context.stop)
        # Only synthetic setup was accelerated. All tested postbox commands,
        # receipt writes and provider guards retain their original FULL/DELETE.
        restore_fixture_durability(self.db)

    def write_snapshot(self):
        self.config_path.write_text(json.dumps({'version': self.version, 'configuration': self.central_cfg}))

    def command(self, kind, payload=None):
        receipt = self.control.enqueue_task(kind=kind, payload=payload or {}, operation_id=op(),
            config_version=self.version, max_attempts=1, actor='owner@example.com', now=self.now)
        task = self.control.claim(now=self.now, lease_seconds=300, kinds=[kind])
        self.assertEqual(task['id'], receipt['task_id'])
        return task

    def finish(self, task, result=None, error=None):
        self.control.finish_result(task_id=task['id'], lease_token=task['lease_token'], now=self.now,
                                   result=result, error_code=error)

    def sync_one(self):
        post_id = self.git.post(text='  用户原样成稿。\n#保留\n', ready=False)
        task = self.command('sync_postbox')
        with patch('xautoposter.github_postbox.GitHubClient', return_value=self.git.client()):
            result = self.workflow.execute(task)
        self.finish(task, result)
        self.assertEqual((result['imported'], result['accepted']), (1, 0))
        return post_id

    def test_sync_pending_owner_receipt_then_original_random_schedule_and_publish_gate(self):
        from xautoposter.github_postbox import Store as PostboxStore
        from xautoposter.scheduling import slots_between
        from xautoposter.util import parse_date
        post_id = self.sync_one()
        self.assertEqual(PostboxStore(self.db).detail(post_id)['status'], 'pending')
        self.assertEqual(self.db.posts(['ready']), [])
        approve = self.command('approve_postbox', {'post_id': post_id, 'expected_revision': 1})
        result = self.workflow.execute(approve)
        post = self.db.one('SELECT * FROM posts WHERE id=?', (result['core_post_id'],))
        self.assertEqual(post['text'], '  用户原样成稿。\n#保留\n')
        self.assertEqual(json.loads(post['evidence_json'])['github_postbox']['target'],
                         {'account_id': '123456789', 'channel_id': self.buffer.channel})
        self.assertEqual(self.pipeline.ready_inventory(), [])
        self.finish(approve, result)
        self.assertEqual(len(self.pipeline.ready_inventory()), 1)
        publication = self.command('publish_inventory')
        with self.assertRaisesRegex(WorkflowError, '^module_paused$'):
            self.workflow.execute(publication)
        self.assertEqual(self.buffer.create_calls, 0)
        self.finish(publication, error='module_paused')
        self.control.set_publication(paused=False, expected_revision=1, operation_id=op(), now=self.now)
        expected = slots_between(self.now, self.cfg, [])
        publication = self.command('publish_inventory')
        published = self.workflow.execute(publication)
        self.assertEqual(published['submitted'], 1)
        queued = self.db.one('SELECT * FROM posts WHERE id=?', (post['id'],))
        self.assertEqual(queued['status'], 'queued')
        self.assertIn(parse_date(queued['due_at']), expected)
        self.assertEqual(queued['text'], post['text'])
        self.assertEqual(self.buffer.create_calls, 1)
        self.assertEqual(self.ai.calls, 0)
        self.assertTrue(all(method == 'GET' for method, _, _ in self.git.calls))
        self.assertEqual(len(self.snapshot_calls), 1)

    def test_private_inbox_import_does_not_require_any_buffer_credential(self):
        from xautoposter.github_postbox import Store as PostboxStore
        self.pipeline.publisher = None
        self.environment['AUTOPOST_ENABLED'] = 'false'
        post_id = self.sync_one()
        self.assertEqual(PostboxStore(self.db).detail(post_id)['status'], 'pending')
        self.assertEqual(self.snapshot_calls, [])
        self.assertEqual(self.db.posts(['ready', 'queued', 'sending', 'published']), [])
        self.assertTrue(all(method == 'GET' for method, _, _ in self.git.calls))

    def test_missing_owner_proof_stale_revision_lease_and_postbox_off_cannot_accept(self):
        from xautoposter.github_postbox import Store as PostboxStore
        post_id = self.sync_one()
        task = self.command('approve_postbox', {'post_id': post_id, 'expected_revision': 1})
        self.db.execute('DELETE FROM central_audit WHERE target_id=?', (task['id'],))
        with self.assertRaisesRegex(WorkflowError, '^content_rejected$'):
            self.workflow.execute(task)
        stale = self.command('approve_postbox', {'post_id': post_id, 'expected_revision': 2})
        with self.assertRaisesRegex(WorkflowError, '^content_rejected$'):
            self.workflow.execute(stale)
        lost = self.command('approve_postbox', {'post_id': post_id, 'expected_revision': 1})
        self.db.execute('UPDATE central_tasks SET lease_expires_at=? WHERE id=?',
                        (iso(self.now - timedelta(seconds=1)), lost['id']))
        before = len(self.snapshot_calls)
        with self.assertRaisesRegex(WorkflowError, '^lease_lost$'):
            self.workflow.execute(lost)
        self.assertEqual(len(self.snapshot_calls), before)
        self.central_cfg['postbox']['enabled'] = False
        self.control.set_config(value=self.central_cfg, expected_version=2, operation_id=op(), now=self.now)
        self.control.apply_config(version=3, now=self.now)
        self.version = 3
        self.write_snapshot()
        disabled = self.command('approve_postbox', {'post_id': post_id, 'expected_revision': 1})
        with self.assertRaisesRegex(WorkflowError, '^module_paused$'):
            self.workflow.execute(disabled)
        self.assertEqual(len(self.snapshot_calls), before)
        self.assertEqual(PostboxStore(self.db).detail(post_id)['status'], 'pending')
        self.assertEqual(self.db.posts(['ready']), [])
        self.assertEqual(self.buffer.create_calls, 0)

    def test_planner_sync_interval_deduplicates_without_creating_owner_approval_or_paid_jobs(self):
        from xautoposter.central_planner import plan
        first = plan(self.control, clock=lambda: self.now)
        self.assertEqual(first['enqueued'], 1)
        task = self.control.claim(now=self.now, kinds=['sync_postbox'])
        self.finish(task, {})
        self.assertEqual(plan(self.control, clock=lambda: self.now)['enqueued'], 0)
        self.now += timedelta(seconds=120)
        self.assertEqual(plan(self.control, clock=lambda: self.now)['enqueued'], 1)
        self.assertEqual(plan(self.control, clock=lambda: self.now + timedelta(seconds=120))['enqueued'], 0)
        tasks = self.db.rows('SELECT kind,actor,max_attempts FROM central_tasks')
        self.assertEqual({row['kind'] for row in tasks}, {'sync_postbox'})
        self.assertTrue(all(row['actor'] == 'system:planner' and row['max_attempts'] == 1 for row in tasks))
        self.assertEqual(self.buffer.create_calls, 0)

    def test_missing_or_malformed_trusted_target_blocks_before_github_or_buffer_reads(self):
        for value in (None, '{', '{}', '{"account_id":"123456789","channel_id":""}'):
            if value is None:
                self.environment.pop('CENTRAL_POSTBOX_TARGET_JSON', None)
            else:
                self.environment['CENTRAL_POSTBOX_TARGET_JSON'] = value
            task = self.command('sync_postbox')
            with self.subTest(value=value), patch('xautoposter.github_postbox.GitHubClient') as github:
                with self.assertRaises(WorkflowError):
                    self.workflow.execute(task)
                github.assert_not_called()
        self.assertEqual(self.snapshot_calls, [])
        self.assertEqual(self.buffer.create_calls, 0)
        self.assertEqual(self.db.posts(['ready']), [])

    def test_live_publisher_identity_drift_blocks_previously_approved_postbox(self):
        post_id = self.sync_one()
        task = self.command('approve_postbox', {'post_id': post_id, 'expected_revision': 1})
        approved = self.workflow.execute(task)
        self.finish(task, approved)
        self.snapshot_account = '987654321'
        self.control.set_publication(paused=False, expected_revision=1, operation_id=op(), now=self.now)
        result = self.workflow.execute(self.command('publish_inventory'))
        self.assertEqual(result['submitted'], 0)
        self.assertEqual(self.buffer.create_calls, 0)
        self.assertEqual(self.db.one('SELECT error FROM posts WHERE id=?',
                         (approved['core_post_id'],))['error'], 'postbox_approval_invalid')

    def test_hourly_paused_reconcile_reads_receipt_in_business_lane_without_publication(self):
        from io import StringIO
        from xautoposter import central_worker
        from xautoposter.central_planner import plan
        post_id = self.sync_one()
        task = self.command('approve_postbox', {'post_id': post_id, 'expected_revision': 1})
        approved = self.workflow.execute(task)
        self.finish(task, approved)
        sent = self.now - timedelta(minutes=2)
        self.db.execute("UPDATE posts SET status='queued',buffer_id='prior-remote',due_at=? WHERE id=?",
                        (iso(sent), approved['core_post_id']))
        post = self.db.one('SELECT * FROM posts WHERE id=?', (approved['core_post_id'],))
        self.buffer.remote = [{'id': 'prior-remote', 'text': post['text'], 'channelId': self.buffer.channel,
                               'status': 'sent', 'dueAt': iso(sent), 'sentAt': iso(sent)}]
        self.control.set_switch(module='global', paused=True, expected_revision=2,
                                operation_id=op(), now=self.now)
        self.assertEqual(plan(self.control, clock=lambda: self.now), {'state': 'paused', 'enqueued': 1})
        read = self.db.one("SELECT * FROM central_tasks WHERE kind='reconcile'")
        self.assertEqual((read['actor'], read['max_attempts']), ('system:planner', 1))
        result = tick(self.control, clock=lambda: self.now, workflow=self.workflow,
                      kinds=['reconcile'], lane='business', observe_runtime=False)
        self.assertEqual(result['completed'][0]['status'], 'succeeded')
        self.assertEqual(self.db.one('SELECT status FROM posts WHERE id=?',
                         (approved['core_post_id'],))['status'], 'published')
        self.assertEqual(len(self.snapshot_calls), 1)
        self.assertEqual(self.buffer.create_calls, 0)
        self.assertTrue(self.control.state(self.now)['publication']['desired_paused'])
        # A remaining unresolved row cannot create 60-second full snapshots.
        unresolved = self.seed(2, now=self.now)
        self.db.execute("UPDATE posts SET status='uncertain' WHERE id=?", (unresolved['id'],))
        self.now += timedelta(minutes=1)
        self.assertEqual(plan(self.control, clock=lambda: self.now)['enqueued'], 0)
        self.now += timedelta(hours=1)
        self.assertEqual(plan(self.control, clock=lambda: self.now)['enqueued'], 1)
        pending = self.db.one("SELECT id,revision FROM central_tasks WHERE kind='reconcile' AND status='queued'")
        self.control.cancel_task(task_id=pending['id'], expected_revision=pending['revision'],
                                 operation_id=op(), actor='owner@example.com', now=self.now)
        self.control.set_switch(module='global', paused=False, expected_revision=3,
                                operation_id=op(), now=self.now)
        self.control.set_publication(paused=False, expected_revision=1, operation_id=op(), now=self.now)
        self.now += timedelta(hours=1)
        plan(self.control, clock=lambda: self.now)
        queued = {row['kind'] for row in self.db.rows("SELECT kind FROM central_tasks WHERE status='queued'")}
        self.assertEqual(queued, {'sync_postbox', 'publish_inventory'})
        # Exercise the actual CLI lane selection without running another job.
        with patch.object(central_worker, 'tick', return_value={'state': 'idle', 'completed': []}) as called, \
                patch('sys.stdout', new=StringIO()):
            for lane in ('business', 'publisher'):
                self.assertEqual(central_worker.main(['tick', '--local-db',
                    self.db.url.removeprefix('sqlite:///'), '--lane', lane]), 0)
                self.assertEqual('reconcile' in called.call_args.kwargs['kinds'], lane == 'business')

    def test_publish_now_accepts_inbox_uuid_and_does_not_wait_for_random_slot(self):
        from xautoposter.publication import publication_for
        from xautoposter.scheduling import slots_between
        from xautoposter.util import parse_date
        post_id = self.sync_one()
        approved = self.workflow.execute(self.command('approve_postbox', {'post_id': post_id, 'expected_revision': 1}))
        self.finish(self.db.one('SELECT * FROM central_tasks WHERE kind=?', ('approve_postbox',)), approved)
        revision = self.control.state(self.now)['publication']['revision']
        self.control.set_publication(paused=False, expected_revision=revision, operation_id=op(), now=self.now)
        calls = []

        def channel_info(now):
            self.buffer._x_account_id = '123456789'
            return {'id': self.buffer.channel, 'isQueuePaused': False, 'isDisconnected': False, 'isLocked': False}

        def share_now(post, now):
            calls.append(post['text'])
            text = publication_for(post)['text']
            return {'id': 'now-1', 'text': text, 'channelId': self.buffer.channel, 'status': 'scheduled',
                    'dueAt': iso(now), 'sentAt': None, 'shareMode': 'shareNow', '_immediate_delay_seconds': 0}

        self.buffer.channel_info = channel_info
        self.buffer.share_now = share_now
        self.buffer.share_queued = lambda *_a, **_k: self.fail('queued edit is a different post')
        result = self.workflow.execute(self.command('publish_now', {'post_id': post_id}))
        self.assertEqual(result['post_id'], approved['core_post_id'])
        self.assertEqual(result['buffer_mutations'], 1)
        self.assertEqual(calls, ['  用户原样成稿。\n#保留\n'])
        saved = self.db.one('SELECT status,due_at,buffer_id,text FROM posts WHERE id=?', (approved['core_post_id'],))
        self.assertEqual((saved['status'], saved['buffer_id'], saved['text']), ('queued', 'now-1', calls[0]))
        self.assertEqual(parse_date(saved['due_at']), self.now)
        self.assertNotIn(self.now, slots_between(self.now, self.cfg, []))
        self.assertEqual(self.buffer.create_calls, 0)
