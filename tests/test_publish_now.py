"""Immediate one-post publication stays on the central command path."""
import json
import os
import uuid
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from test_system import NOW, Base, StubHTTP
from xautoposter.buffer import AmbiguousDelivery, Buffer, QueueFull, immediate_delay_seconds
from xautoposter.central_control import Store
from xautoposter.central_runtime import CentralSubmissionBlocked, require_new_submission
from xautoposter.central_workflow import Workflow, WorkflowError
from xautoposter.publication import publication_for
from xautoposter.scheduling import counts_by_day, slots_between
from xautoposter.util import iso, parse_date


def op():
    return str(uuid.uuid4())


class ImmediateAPI:
    channel = 'fixture-channel'

    def __init__(self):
        self.calls = []
        self.mode = 'ok'
        self.queue_paused = False
        self._x_account_id = '123456789'
        self.remote = None

    def channel_info(self, now):
        self.calls.append('channel')
        return {'id': self.channel, 'isQueuePaused': self.queue_paused,
                'isDisconnected': False, 'isLocked': False, 'serviceId': self._x_account_id}

    def share_now(self, post, now):
        text = publication_for(post)['text']
        self.calls.append(('share_now', text))
        if self.mode == 'ambiguous':
            raise AmbiguousDelivery()
        if self.mode == 'full':
            raise QueueFull()
        delay = 0 if self.mode != 'delayed' else 45
        due = now + timedelta(seconds=delay)
        return {'id': 'buffer-now', 'text': text, 'channelId': self.channel, 'status': 'scheduled',
                'dueAt': iso(due), 'sentAt': None, 'shareMode': 'shareNow',
                '_immediate_delay_seconds': delay}

    def get_post(self, remote_id, now):
        self.calls.append(('read', remote_id))
        if self.remote is None or self.remote.get('id') != remote_id:
            return None
        return dict(self.remote)

    def share_queued(self, remote_id, now):
        self.calls.append(('share_queued', remote_id))
        if self.mode == 'ambiguous':
            raise AmbiguousDelivery()
        remote = dict(self.remote)
        remote.update(status='scheduled', dueAt=iso(now), shareMode='shareNow')
        self.remote = remote
        return {**remote, '_immediate_delay_seconds': 0}


class PublishNowTests(Base):
    def setUp(self):
        super().setUp()
        self.control = Store(self.db)
        self.control.initialize_local()
        from xautoposter.central_config import DEFAULT_CONFIG
        import copy
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        self.control.set_config(value=cfg, expected_version=1, operation_id=op(),
                                actor='owner@example.com', now=NOW)
        self.control.apply_config(version=2, now=NOW)
        self.control.set_switch(module='global', paused=False, expected_revision=1,
                                operation_id=op(), now=NOW)
        self.control.set_publication(paused=False, expected_revision=1, operation_id=op(), now=NOW)
        self.api = ImmediateAPI()
        self.pipeline.publisher = self.api
        self.cfg['schedule'].update(mode='random_daily', random_seed='a' * 64, daily_target=1,
                                    minimum_gap_minutes=45, lookahead_hours=24)
        self.workflow = Workflow(self.control, clock=lambda: NOW, pipeline=self.pipeline,
                                 environ={'AUTOPOST_ENABLED': 'true'})

    def command(self, post_id):
        receipt = self.control.enqueue_task(
            kind='publish_now', payload={'post_id': post_id}, operation_id=op(),
            config_version=2, max_attempts=1, actor='owner@example.com', now=NOW)
        task = self.control.claim(now=NOW, lease_seconds=300, kinds=['publish_now'])
        self.assertEqual(task['id'], receipt['task_id'])
        return task

    def test_ready_post_uses_share_now_and_counts_toward_later_schedule(self):
        post = self.seed(1)
        other = self.seed(2)
        result = self.workflow.execute(self.command(post['id']))
        self.assertEqual(result['share_mode'], 'shareNow')
        self.assertEqual(result['delay_seconds'], 0)
        self.assertEqual(result['buffer_mutations'], 1)
        self.assertTrue(result['counts_toward_daily_target'])
        self.assertTrue(result['counts_toward_minimum_gap'])
        self.assertTrue(result['bypasses_random_slot'])
        self.assertIn('没有额外等待', result['notice'])
        saved = self.db.one('SELECT * FROM posts WHERE id=?', (post['id'],))
        self.assertEqual(saved['status'], 'queued')
        self.assertEqual(saved['buffer_id'], 'buffer-now')
        self.assertEqual(parse_date(saved['due_at']), NOW)
        self.assertNotIn(NOW, slots_between(NOW, self.cfg, []))
        day = str(NOW.astimezone(__import__('zoneinfo').ZoneInfo(self.cfg['schedule']['timezone'])).date())
        self.assertGreaterEqual(counts_by_day(self.db, [], self.cfg).get(day, 0), self.cfg['schedule']['daily_target'])
        gap = self.cfg['schedule']['minimum_gap_minutes'] * 60
        self.assertTrue(all(abs((slot - NOW).total_seconds()) >= gap for slot in slots_between(NOW, self.cfg, [saved['due_at']])))
        self.assertEqual([call[0] for call in self.api.calls if isinstance(call, tuple)], ['share_now'])
        self.assertEqual(self.db.one('SELECT status FROM posts WHERE id=?', (other['id'],))['status'], 'ready')
        audit = self.db.one('SELECT kind,actor FROM central_audit WHERE target_id=?', (result['task_id'],))
        self.assertEqual(audit['kind'], 'publish_now')
        self.assertEqual(audit['actor'], 'owner@example.com')

    def test_delay_is_labeled_from_buffer_time(self):
        post = self.seed(1)
        self.api.mode = 'delayed'
        result = self.workflow.execute(self.command(post['id']))
        self.assertEqual(result['delay_seconds'], 45)
        self.assertIn('45 秒', result['notice'])
        self.assertEqual(parse_date(self.db.one('SELECT due_at FROM posts WHERE id=?', (post['id'],))['due_at']),
                         NOW + timedelta(seconds=45))

    def test_pause_autopost_and_buffer_queue_block_before_share(self):
        post = self.seed(1)
        self.db.set_paused(True, 'operator', NOW)
        with self.assertRaisesRegex(WorkflowError, 'module_paused'):
            self.workflow.execute(self.command(post['id']))
        self.assertEqual(self.api.calls, [])
        self.db.set_paused(False, 'operator', NOW)
        self.workflow.environ['AUTOPOST_ENABLED'] = 'false'
        with self.assertRaisesRegex(WorkflowError, 'module_paused'):
            self.workflow.execute(self.command(post['id']))
        self.assertEqual(self.api.calls, [])
        self.workflow.environ['AUTOPOST_ENABLED'] = 'true'
        self.api.queue_paused = True
        with self.assertRaisesRegex(WorkflowError, 'module_paused'):
            self.workflow.execute(self.command(post['id']))
        self.assertEqual(self.api.calls, ['channel'])
        self.assertEqual(self.db.one('SELECT status FROM posts WHERE id=?', (post['id'],))['status'], 'ready')

    def test_same_task_and_second_task_do_not_create_twice(self):
        post = self.seed(1)
        task = self.command(post['id'])
        first = self.workflow.execute(task)
        second = self.workflow.execute(task)
        self.assertEqual(second['buffer_id'], first['buffer_id'])
        self.assertEqual(second['buffer_mutations'], 1)
        shares = [call for call in self.api.calls if isinstance(call, tuple) and call[0] == 'share_now']
        self.assertEqual(len(shares), 1)
        again = self.command(post['id'])
        replay = self.workflow.execute(again)
        self.assertEqual(replay['buffer_mutations'], 0)
        self.assertEqual(replay['outcome'], 'already_due')
        self.assertEqual(len([call for call in self.api.calls if isinstance(call, tuple) and call[0] == 'share_now']), 1)

    def test_unknown_create_is_not_retried(self):
        post = self.seed(1)
        self.api.mode = 'ambiguous'
        task = self.command(post['id'])
        with self.assertRaisesRegex(WorkflowError, 'external_result_unknown'):
            self.workflow.execute(task)
        self.assertEqual(self.db.one('SELECT status FROM posts WHERE id=?', (post['id'],))['status'], 'uncertain')
        with self.assertRaisesRegex(WorkflowError, 'external_result_unknown'):
            self.workflow.execute(task)
        fresh = self.command(post['id'])
        with self.assertRaisesRegex(WorkflowError, 'content_rejected'):
            self.workflow.execute(fresh)
        self.assertEqual(len([c for c in self.api.calls if isinstance(c, tuple)]), 1)

    def test_definite_rejection_returns_ready_for_a_new_command_only(self):
        post = self.seed(1)
        self.api.mode = 'full'
        task = self.command(post['id'])
        with self.assertRaisesRegex(WorkflowError, 'provider_rejected'):
            self.workflow.execute(task)
        self.assertEqual(self.db.one('SELECT status FROM posts WHERE id=?', (post['id'],))['status'], 'ready')
        with self.assertRaisesRegex(WorkflowError, 'provider_rejected'):
            self.workflow.execute(task)
        self.api.mode = 'ok'
        result = self.workflow.execute(self.command(post['id']))
        self.assertEqual(result['buffer_mutations'], 1)

    def test_queued_post_is_edited_not_created(self):
        post = self.seed(1)
        later = iso(NOW + timedelta(hours=5))
        self.db.update_post(post['id'], NOW, status='queued', buffer_id='remote-1', due_at=later)
        self.api.remote = {'id': 'remote-1', 'text': post['text'], 'channelId': self.api.channel,
                           'status': 'scheduled', 'dueAt': later, 'sentAt': None, 'shareMode': 'customScheduled'}
        result = self.workflow.execute(self.command(post['id']))
        self.assertEqual(result['action'], 'edit')
        self.assertEqual(result['buffer_id'], 'remote-1')
        self.assertEqual(parse_date(self.db.one('SELECT due_at FROM posts WHERE id=?', (post['id'],))['due_at']), NOW)
        self.assertNotIn('share_now', [call[0] for call in self.api.calls if isinstance(call, tuple)])
        self.assertIn(('share_queued', 'remote-1'), self.api.calls)

    def test_planner_cannot_enqueue_publish_now(self):
        from xautoposter.central_control import CentralControlError
        with self.assertRaises(CentralControlError):
            self.control.enqueue_task(kind='publish_now', payload={'post_id': str(uuid.uuid4())},
                                      operation_id=op(), config_version=2, max_attempts=1,
                                      actor='system:planner', now=NOW)

    def test_cli_enqueues_audited_task_without_calling_buffer(self):
        from xautoposter.cli import main
        post_id = str(uuid.uuid4())
        out = StringIO()
        with patch.dict(os.environ, {'CENTRAL_CONTROL_ENABLED': 'true', 'DATABASE_URL': self.db.url}), \
                patch('sys.stdout', out):
            code = main(['publish-now', '--post-id', post_id, '--actor', 'owner@example.com'])
        self.assertEqual(code, 0)
        body = json.loads(out.getvalue())
        self.assertEqual(body['buffer_calls'], 0)
        self.assertEqual(body['executor'], 'central_publisher_worker')
        row = self.db.one('SELECT kind,payload_json,max_attempts FROM central_tasks WHERE id=?', (body['task_id'],))
        self.assertEqual(row['kind'], 'publish_now')
        self.assertEqual(row['max_attempts'], 1)
        self.assertEqual(json.loads(row['payload_json']), {'post_id': post_id})
        self.assertEqual(self.api.calls, [])

    def test_share_now_gate_rejects_scheduled_mode_and_content_edits(self):
        self.control.enqueue_task(kind='publish_now', payload={'post_id': str(uuid.uuid4())},
                                  operation_id=op(), config_version=2, max_attempts=1,
                                  actor='owner@example.com', now=NOW)
        task = self.control.claim(now=NOW, lease_seconds=300, kinds=['publish_now'])
        context = {'task_id': task['id'], 'lease_token': task['lease_token']}
        http = StubHTTP([{'data': {'createPost': {'__typename': 'PostActionSuccess', 'post': {
            'id': 'buffer-fixture', 'channelId': 'chan', 'text': '用户原样。',
            'status': 'scheduled', 'dueAt': iso(NOW), 'sentAt': None, 'shareMode': 'shareNow'}}}}])
        api = Buffer('fixture', 'org', 'chan', http, self.db, self.cfg)
        api.central_submission_context = context
        with patch.dict(os.environ, {'CENTRAL_CONTROL_ENABLED': 'true'}):
            remote = api.share_now({'text': '用户原样。', 'evidence_json': '{}'}, NOW)
        self.assertEqual(remote['_immediate_delay_seconds'], 0)
        sent = http.calls[0][1]['payload']['variables']['input']
        self.assertEqual(sent['mode'], 'shareNow')
        self.assertNotIn('dueAt', sent)
        self.assertIsNone(immediate_delay_seconds({'status': 'scheduled', 'dueAt': iso(NOW + timedelta(hours=2))}, NOW))
        with patch.dict(os.environ, {'CENTRAL_CONTROL_ENABLED': 'true'}):
            with self.assertRaises(CentralSubmissionBlocked):
                require_new_submission(self.db, NOW, submission_context=context, mutation_kind='publish_now',
                                       mutation_input={'id': 'remote', 'text': '改写', 'mode': 'shareNow',
                                                       'schedulingType': 'automatic'})
            with self.assertRaises(CentralSubmissionBlocked):
                require_new_submission(self.db, NOW, submission_context=context, mutation_kind='publish_inventory',
                                       mutation_input={'channelId': 'chan', 'text': '用户原样。', 'mode': 'customScheduled',
                                                       'schedulingType': 'automatic', 'dueAt': iso(NOW)})


class PublishNowLaneTests(Base):
    def test_publisher_lane_includes_publish_now(self):
        from xautoposter import central_worker
        with patch.object(central_worker, 'tick', return_value={'state': 'idle', 'completed': []}) as called, \
                patch('sys.stdout', new=StringIO()):
            self.assertEqual(central_worker.main(['tick', '--local-db', self.db.url.removeprefix('sqlite:///'),
                                                   '--lane', 'publisher']), 0)
            self.assertIn('publish_now', called.call_args.kwargs['kinds'])
            self.assertEqual(central_worker.main(['tick', '--local-db', self.db.url.removeprefix('sqlite:///'),
                                                   '--lane', 'business']), 0)
            self.assertNotIn('publish_now', called.call_args.kwargs['kinds'])
