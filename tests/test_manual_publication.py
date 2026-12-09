"""Owner-reviewed queue insertion and readback; no model/provider traffic."""
import copy
import json
import os
import sqlite3
import tempfile
import unittest
import uuid
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test_system import NOW, NoNetwork
from sqlite_fixtures import fixture_database, restore_fixture_durability
from xautoposter.chat_selection import prepare_chat_sources
from xautoposter.config import load
from xautoposter.content_workbench import Store, WorkbenchError, encoded, sha
from xautoposter.ai import BudgetExceeded
from xautoposter.demo import FixtureBuffer, news_fixtures
from xautoposter.manual_publication import approval_reason, bridge, refresh_receipts
from xautoposter.quality import draft_check
from xautoposter.pipeline import Pipeline
from xautoposter.scheduling import daily_quiet_window
from xautoposter.util import digest, iso, parse_date


class ManualPublicationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db = fixture_database('sqlite:///' + temporary.name + '/test.sqlite', initialize=True)
        self.addCleanup(self.db.close)
        self.store = Store(self.db)
        self.store.initialize_local()
        self.db.conn.executescript(Path('xautoposter/manual_publication_schema.sql').read_text())
        self.cfg = load()
        self.news = news_fixtures(NOW, count=1)
        self.cfg['sources'] = [{'id': 'fixture', 'kind': 'rss', 'url': 'https://example.com/feed',
            'allowed_domains': ['example.com', 'fixture.example'], 'publisher': self.news[0]['publisher'],
            'trust': .95, 'primary': True, 'enabled': False}]
        self.db.add_news(self.news, NOW)
        self.publisher = SimpleNamespace(channel='0123456789abcdef01234567', _x_account_id='1234567890')
        self.pipe = Pipeline(self.cfg, self.db, NoNetwork(), NoNetwork(), self.publisher, NoNetwork())
        self.db.set_paused(False, 'fixture owner approval', NOW)
        self.env = patch.dict(os.environ, {'CONTENT_MANUAL_PUBLICATION_ENABLED': 'true'})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.selection = {'title': '公开记录的具体价值', 'content_type': 'ai_news',
            'news_ids': [self.news[0]['id']], 'reason': '让读者能核查测量的假设。'}
        self.claims = [{'statement': 'Atlas 开放了卫星校准记录。', 'source_id': self.news[0]['id'],
                        'quote': self.news[0]['summary']}]
        self.body = 'Atlas 开放了卫星校准记录。我的判断：读结果之前先看看测量假设，才能知道结论适用的边界。'
        with self.db.lock() as acquired:
            self.assertTrue(acquired)
            prepare_chat_sources(self.pipe, NOW)
        self.brief = self.db.one('SELECT * FROM studio_briefs')
        saved = self.store.save(brief_id=self.brief['id'], body=self.body, claims=self.claims,
            producer='chatgpt', operation_id=str(uuid.uuid4()), now=NOW, selection=self.selection)
        self.draft_id = saved['id']
        self.request_id = str(uuid.uuid4())
        cluster = {'key': 'manual:' + digest(self.news[0]['id']), 'label': self.selection['title'],
                   'content_type': self.selection['content_type'], 'news': self.news,
                   'news_ids': self.selection['news_ids']}
        checked, reason = draft_check({'body': self.body, 'claims': self.claims}, cluster, self.cfg, [])
        self.assertIsNone(reason)
        draft = self.store.current(self.draft_id)
        self.payload = {'version': 1, 'draft_id': self.draft_id, 'revision': 1,
            'brief_id': self.brief['id'], 'content_hash': draft['content_hash'], 'text': checked['text'],
            'claims': self.claims, 'selection': self.selection, 'source_digest': self.brief['source_digest'],
            'policy_hash': self.brief['policy_hash'], 'target': {'account_id': self.publisher._x_account_id,
                'channel_id': self.publisher.channel}, 'confirm_until': iso(NOW + timedelta(minutes=10)),
            'review_mode': 'owner_manual'}
        self.insert_request()
        # Tests begin with a committed synthetic request. Restore the original
        # disk synchronization before any tested receipt/unknown-result logic.
        # StudioPublishingTests also calls this setup and then selects its own
        # pre-existing synchronous=OFF mode; no new helper method on self is needed.
        restore_fixture_durability(self.db)

    def insert_request(self):
        self.db.execute('INSERT INTO studio_publications(id,draft_id,revision,request_hash,preview_hash,payload_json,'
            'owner_sub,status,created_at,expires_at,updated_at,result_json) VALUES(?,?,?,?,?,?,?,\'requested\',?,?,?,\'{}\')',
            (self.request_id, self.draft_id, 1, 'request-hash', sha(encoded(self.payload)), encoded(self.payload),
             'verified-owner', iso(NOW), self.payload['confirm_until'], iso(NOW)))

    def consume(self, now=NOW, **kwargs):
        with self.db.lock() as acquired:
            self.assertTrue(acquired)
            return bridge(self.pipe, now, 'fixture-run',
                          publication_slots=(now + timedelta(minutes=15),), **kwargs)

    def change_payload(self, **changes):
        self.payload = {**self.payload, **changes}
        self.db.execute('UPDATE studio_publications SET payload_json=?,preview_hash=?,expires_at=?',
                        (encoded(self.payload), sha(encoded(self.payload)), self.payload['confirm_until']))

    def ready_post(self):
        self.assertEqual(self.consume()['status'], 'ready')
        return self.db.one('SELECT * FROM posts')

    def assert_no_calls(self):
        self.assertEqual(self.db.one('SELECT COUNT(*) n FROM api_usage')['n'], 0)

    def test_exact_owner_revision_enters_original_queue_without_model_scores_or_calls(self):
        before = copy.deepcopy(self.cfg)
        post = self.ready_post()
        self.assertEqual(post['review_mode'], 'owner_manual')
        self.assertIsNone(post['quality_score'])
        self.assertIsNone(post['value_score'])
        self.assertEqual(post['status'], 'ready')
        self.assertIsNone(post['buffer_id'])
        self.assertIsNone(approval_reason(self.pipe, post))
        self.assertEqual(self.store.current(self.draft_id)['approval_post_id'], post['id'])
        self.assertEqual(self.cfg, before)
        self.assert_no_calls()

    def test_disabled_or_paused_or_no_slot_never_claims_request(self):
        self.assertEqual(self.consume(environ={})['status'], 'disabled')
        self.db.set_paused(True, 'existing production pause', NOW)
        self.assertEqual(self.consume()['status'], 'paused')
        self.db.set_paused(False, 'fixture', NOW)
        with self.db.lock():
            report = bridge(self.pipe, NOW, 'fixture-run', publication_slots=())
        self.assertEqual(report['status'], 'no_publication_slot')
        self.assertEqual(self.db.one('SELECT status FROM studio_publications')['status'], 'requested')
        self.assertEqual(self.db.one('SELECT COUNT(*) n FROM posts')['n'], 0)
        self.assert_no_calls()

    def test_confirmed_request_can_wait_for_the_original_hourly_worker(self):
        self.assertEqual(self.consume(NOW + timedelta(hours=1))['status'], 'ready')
        self.assert_no_calls()

    def test_confirmation_dated_after_deadline_or_over_ten_minutes_is_rejected(self):
        for until in [NOW - timedelta(seconds=1), NOW + timedelta(minutes=11)]:
            with self.subTest(until=until):
                self.db.execute("UPDATE studio_publications SET status='requested'")
                self.change_payload(confirm_until=iso(until))
                report = self.consume()
                self.assertEqual(report['reason'], 'confirmation_expired')
                self.assertEqual(self.db.one('SELECT COUNT(*) n FROM posts')['n'], 0)

    def test_request_cannot_be_consumed_before_its_recorded_confirmation(self):
        self.db.execute('UPDATE studio_publications SET created_at=?', (iso(NOW + timedelta(minutes=1)),))
        self.assertEqual(self.consume()['reason'], 'confirmation_expired')

    def test_old_source_pack_is_not_rejuvenated_by_confirmation(self):
        report = self.consume(NOW + timedelta(days=1))
        self.assertEqual(report['status'], 'expired')
        self.assertEqual(report['reason'], 'brief_expired')
        self.assertEqual(self.db.one('SELECT COUNT(*) n FROM posts')['n'], 0)

    def test_source_must_remain_fresh_until_an_existing_slot(self):
        with self.db.lock():
            report = bridge(self.pipe, NOW, 'fixture-run', publication_slots=(NOW + timedelta(days=1),))
        self.assertEqual(report['reason'], 'source_expires_before_slot')
        self.assertEqual(self.db.one('SELECT COUNT(*) n FROM posts')['n'], 0)

    def test_target_change_and_missing_account_identity_block_approval(self):
        self.publisher._x_account_id = '9876543210'
        self.assertEqual(self.consume()['reason'], 'publication_target_changed')
        self.db.execute("UPDATE studio_publications SET status='requested'")
        self.publisher._x_account_id = None
        self.assertEqual(self.consume()['reason'], 'publication_target_changed')

    def test_new_revision_requires_a_new_owner_confirmation(self):
        self.store.save(brief_id=self.brief['id'], draft_id=self.draft_id, expected_revision=1,
            body=self.body + '先读原始记录。', claims=self.claims, producer='console',
            operation_id=str(uuid.uuid4()), now=NOW, selection=self.selection)
        self.assertEqual(self.consume()['reason'], 'publication_revision_or_policy_changed')
        self.assertEqual(self.db.one('SELECT COUNT(*) n FROM posts')['n'], 0)

    def test_changed_policy_does_not_bypass_original_gates(self):
        self.cfg['editorial']['min_quality_score'] += 1
        self.assertEqual(self.consume()['reason'], 'publication_revision_or_policy_changed')
        self.assert_no_calls()

    def test_changed_or_unreceipted_selection_is_rejected(self):
        self.change_payload(selection={**self.selection, 'title': '未保存的新选题'})
        self.assertEqual(self.consume()['reason'], 'manual_selection_receipt_missing')

    def test_unconfirmed_weak_source_gate_cannot_be_bypassed_by_manual_review(self):
        # Preserve a valid frozen source pack and receipt, but make the current
        # evidence rule reject it. No numeric rank score is invented to qualify.
        with patch('xautoposter.manual_publication.source_evidence_sufficient', return_value=False):
            report = self.consume()
        self.assertEqual(report['reason'], 'insufficient_source_evidence')
        self.assertEqual(self.db.one('SELECT COUNT(*) n FROM posts')['n'], 0)
        self.assert_no_calls()

    def test_modified_text_cannot_be_approved_by_a_different_preview(self):
        self.change_payload(text='未确认的新正文')
        self.assertEqual(self.consume()['reason'], 'publication_preview_changed')

    def test_malformed_or_tampered_request_is_recorded_and_never_claimed(self):
        for raw in ['[]', '{', encoded({**self.payload, 'revision': True})]:
            with self.subTest(raw=raw):
                self.db.execute("UPDATE studio_publications SET status='requested',payload_json=?", (raw,))
                report = self.consume()
                self.assertEqual(report['reason'], 'publication_integrity_failed')
                self.assertEqual(self.db.one('SELECT COUNT(*) n FROM posts')['n'], 0)

    def test_lost_draft_compare_and_swap_rolls_back_post_and_approval(self):
        original = self.db.execute
        def lost(sql, parameters=()):
            if sql.startswith('UPDATE studio_drafts SET status=\'approved\''):
                return SimpleNamespace(rowcount=0)
            return original(sql, parameters)
        with patch.object(self.db, 'execute', side_effect=lost):
            with self.assertRaisesRegex(WorkbenchError, 'publication_revision_or_policy_changed'):
                self.consume()
        self.assertEqual(self.db.one('SELECT COUNT(*) n FROM posts')['n'], 0)
        self.assertEqual(self.store.current(self.draft_id)['status'], 'editing')
        self.assertEqual(self.db.one('SELECT status FROM studio_publications')['status'], 'requested')

    def test_repeated_consumption_never_creates_another_post(self):
        self.ready_post()
        self.assertEqual(self.consume()['status'], 'empty')
        self.assertEqual(self.db.one('SELECT COUNT(*) n FROM posts')['n'], 1)
        self.assert_no_calls()

    def test_duplicate_existing_text_is_rejected_without_marking_source_used(self):
        self.db.execute('INSERT INTO topics(id,label,created_at) VALUES(?,?,?)', ('old', 'existing event', iso(NOW)))
        self.db.execute('INSERT INTO posts(id,topic_id,text,text_hash,evidence_json,quality_score,value_score,'
            'generated_at,expires_at,status,run_id,updated_at) VALUES(?,?,?,?,?,95,90,?,?,\'ready\',?,?)',
            ('old', 'old', self.payload['text'], digest(self.payload['text']), '{}', iso(NOW),
             iso(NOW + timedelta(hours=10)), 'existing', iso(NOW)))
        report = self.consume()
        self.assertEqual(report['status'], 'rejected')
        self.assertEqual(self.db.one('SELECT used FROM news')['used'], 0)
        self.assertEqual(self.db.one('SELECT COUNT(*) n FROM posts')['n'], 1)

    def test_immutable_approval_cannot_be_forged_with_model_scores_or_modified_evidence(self):
        post = self.ready_post()
        for change in [{'quality_score': 100}, {'value_score': 100}, {'review_mode': 'model'},
                       {'text': post['text'] + '未确认'}, {'id': str(uuid.uuid4())}]:
            with self.subTest(change=change):
                self.assertIsNotNone(approval_reason(self.pipe, {**post, **change}))
        evidence = json.loads(post['evidence_json'])
        evidence['news'][0]['summary'] = 'edited source'
        self.assertIsNotNone(approval_reason(self.pipe, {**post, 'evidence_json': encoded(evidence)}))

    def test_approval_does_not_allow_a_modified_draft_after_ready(self):
        post = self.ready_post()
        self.db.execute("UPDATE studio_drafts SET status='editing'")
        self.assertIsNotNone(approval_reason(self.pipe, post))

    def test_refresh_reflects_queue_state_without_any_provider_call(self):
        post = self.ready_post()
        self.db.execute("UPDATE posts SET status='queued',buffer_id='buffer-test',due_at=? WHERE id=?",
                        (iso(NOW + timedelta(hours=1)), post['id']))
        result = refresh_receipts(self.pipe, NOW)
        self.assertEqual((result['updated'], result['network_calls']), (1, 0))
        record = self.db.one('SELECT * FROM studio_publications')
        self.assertEqual(record['status'], 'ready')
        receipt = json.loads(record['result_json'])
        self.assertEqual(receipt['status'], 'queued')
        self.assertEqual(receipt['buffer_id'], 'buffer-test')
        self.assertFalse(receipt['delivery_verified'])
        self.assertIsNone(receipt['x_url'])
        self.assertIsNone(approval_reason(self.pipe, self.db.one('SELECT * FROM posts')))

    def test_provider_sent_without_real_x_identity_is_not_published(self):
        post = self.ready_post()
        self.db.execute("UPDATE posts SET status='published',buffer_id='buffer-test',published_at=? WHERE id=?",
                        (iso(NOW), post['id']))
        refresh_receipts(self.pipe, NOW)
        receipt = json.loads(self.db.one('SELECT result_json FROM studio_publications')['result_json'])
        self.assertEqual(receipt['status'], 'awaiting_delivery_receipt')
        self.assertIsNone(receipt['x_url'])
        self.assertIsNone(receipt['published_at'])

    def test_real_original_delivery_receipt_is_required_for_verified_publication(self):
        post = self.ready_post()
        self.db.execute("UPDATE posts SET status='published',buffer_id='buffer-test',published_at=? WHERE id=?",
                        (iso(NOW), post['id']))
        url = 'https://x.com/1234567890/status/1234567890123456789'
        self.assertTrue(self.db.record_published_receipt(post['id'], {
            'id': 'buffer-test', 'channelId': self.publisher.channel, 'status': 'sent',
            'sentAt': iso(NOW), 'externalLink': url, 'text': post['text']}, NOW,
            channel_id=self.publisher.channel, account_id=self.publisher._x_account_id))
        refresh_receipts(self.pipe, NOW)
        receipt = json.loads(self.db.one('SELECT result_json FROM studio_publications')['result_json'])
        self.assertEqual(receipt['status'], 'published')
        self.assertEqual(receipt['x_url'], url)
        self.assertTrue(receipt['delivery_verified'])
        self.assert_no_calls()

    def test_refresh_preserves_approval_but_never_copies_unmatched_post_data(self):
        self.ready_post()
        self.db.execute("UPDATE studio_publications SET result_json=?", (encoded({'post_id': 'unrelated'}),))
        before = self.db.one('SELECT * FROM studio_publications')
        result = refresh_receipts(self.pipe, NOW)
        self.assertEqual(result['invalid'], 1)
        self.assertEqual(self.db.one('SELECT * FROM studio_publications'), before)

    def test_historical_delivery_readback_survives_current_policy_change(self):
        post = self.ready_post()
        self.db.execute("UPDATE posts SET status='queued',buffer_id='buffer-test' WHERE id=?", (post['id'],))
        self.cfg['editorial']['min_quality_score'] += 1
        current = self.db.one('SELECT * FROM posts')
        self.assertIsNotNone(approval_reason(self.pipe, current))
        result = refresh_receipts(self.pipe, NOW)
        self.assertEqual(result['updated'], 1)
        receipt = json.loads(self.db.one('SELECT result_json FROM studio_publications')['result_json'])
        self.assertEqual(receipt['status'], 'queued')
        self.assertFalse(receipt['delivery_verified'])

    def test_refresh_disabled_does_not_require_optional_tables(self):
        self.db.execute('DROP TABLE studio_publications')
        with patch.dict(os.environ, {'CONTENT_MANUAL_PUBLICATION_ENABLED': 'false'}):
            self.assertEqual(refresh_receipts(self.pipe, NOW)['status'], 'disabled')

    def test_schema_forbids_fake_numeric_manual_scores_and_missing_model_scores(self):
        post = self.ready_post()
        for sql in ["UPDATE posts SET quality_score=100 WHERE id=?",
                    "UPDATE posts SET review_mode='model' WHERE id=?"]:
            with self.assertRaises(sqlite3.IntegrityError):
                self.db.execute(sql, (post['id'],))

    def run_manual_pipeline(self, *, publisher=None, now=NOW):
        buffer = publisher or FixtureBuffer()
        buffer.channel = self.publisher.channel
        buffer._x_account_id = self.publisher._x_account_id
        self.pipe.publisher = buffer
        self.cfg['schedule'].update(mode='fixed', lookahead_hours=3,
            slots=['08:37', '09:37', '10:37'], daily_target=10, minimum_gap_minutes=45)
        with patch.object(self.pipe, 'generate', side_effect=AssertionError('manual run called AI generation')):
            report = self.pipe.run(now, manual_only=True)
        return report, buffer

    def test_existing_pipeline_queues_manual_draft_with_no_model_client(self):
        report, buffer = self.run_manual_pipeline()
        self.assertEqual(report['submitted'], 1)
        self.assertEqual(buffer.create_calls, 1)
        post = self.db.one('SELECT * FROM posts')
        self.assertEqual(post['status'], 'queued')
        self.assertEqual(post['due_at'], iso(NOW + timedelta(minutes=20)))
        self.assertEqual(self.db.one('SELECT COUNT(*) n FROM posts')['n'], 1)
        self.assertEqual(self.cfg['schedule']['daily_target'], 10)
        self.assert_no_calls()

    def test_manual_only_run_does_not_publish_or_reserve_inventory_for_model_drafts(self):
        self.db.execute('INSERT INTO topics(id,label,created_at) VALUES(?,?,?)', ('model-topic', 'another event', iso(NOW)))
        self.db.execute('INSERT INTO posts(id,topic_id,text,text_hash,evidence_json,quality_score,value_score,'
            'generated_at,expires_at,status,run_id,updated_at) VALUES(?,?,?,?,?,95,90,?,?,\'ready\',?,?)',
            ('model-post', 'model-topic', 'A separate model-approved post stays in inventory.', 'model-text-hash',
             encoded({'policy_hash': self.pipe.policy_hash(), 'news': [], 'claims': []}), iso(NOW),
             iso(NOW + timedelta(hours=10)), 'existing', iso(NOW)))
        self.cfg['schedule']['max_per_run'] = 1
        report, buffer = self.run_manual_pipeline()
        self.assertEqual(report['submitted'], 1)
        self.assertEqual(buffer.create_calls, 1)
        self.assertEqual(self.db.one("SELECT status FROM posts WHERE id='model-post'")['status'], 'ready')
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM posts WHERE review_mode='owner_manual'")['n'], 1)
        self.assert_no_calls()

    def test_original_pause_stops_manual_publication_without_changing_pause(self):
        self.db.set_paused(True, 'owner kept production paused', NOW)
        report, buffer = self.run_manual_pipeline()
        self.assertEqual(report['status'], 'paused')
        self.assertEqual(buffer.create_calls, 0)
        self.assertEqual(self.db.paused()['paused'], 1)
        self.assertEqual(self.db.one('SELECT status FROM studio_publications')['status'], 'requested')
        self.assert_no_calls()

    def test_existing_provider_queue_blocks_slots_inside_45_minute_gap(self):
        buffer = FixtureBuffer()
        buffer.remote.append({'id': 'existing-provider-id', 'text': 'existing queued provider content',
            'channelId': self.publisher.channel, 'status': 'scheduled',
            'dueAt': iso(NOW + timedelta(minutes=3)), 'createdAt': iso(NOW), 'sentAt': None})
        report, buffer = self.run_manual_pipeline(publisher=buffer)
        self.assertEqual(report['submitted'], 1)
        self.assertEqual(self.db.one('SELECT due_at FROM posts')['due_at'], iso(NOW + timedelta(minutes=80)))
        self.assertEqual(buffer.remote[0]['id'], 'existing-provider-id')
        self.assert_no_calls()

    def test_daily_ten_provider_limit_leaves_manual_request_unclaimed(self):
        buffer = FixtureBuffer()
        buffer.daily_limits = lambda *args: {'limit': 100, 'isAtLimit': False, 'scheduled': 10, 'sent': 0}
        report, buffer = self.run_manual_pipeline(publisher=buffer)
        self.assertEqual(report['submitted'], 0)
        self.assertEqual(buffer.create_calls, 0)
        self.assertEqual(self.db.one('SELECT status FROM studio_publications')['status'], 'requested')
        self.assertEqual(self.db.one('SELECT COUNT(*) n FROM posts')['n'], 0)

    def test_unknown_delivery_pauses_and_never_blindly_retries(self):
        buffer = FixtureBuffer()
        buffer.mode = 'timeout_absent'
        report, buffer = self.run_manual_pipeline(publisher=buffer)
        self.assertEqual(report['status'], 'paused')
        self.assertEqual(buffer.create_calls, 1)
        self.assertEqual(self.db.one('SELECT status FROM posts')['status'], 'uncertain')
        again, buffer = self.run_manual_pipeline(publisher=buffer, now=NOW + timedelta(minutes=1))
        self.assertEqual(again['status'], 'paused')
        self.assertEqual(buffer.create_calls, 1)
        receipt = json.loads(self.db.one('SELECT result_json FROM studio_publications')['result_json'])
        self.assertEqual(receipt['status'], 'uncertain')
        self.assertIsNone(receipt['x_url'])
        self.assert_no_calls()

    def test_original_provider_budget_gate_keeps_manual_post_unsubmitted(self):
        buffer = FixtureBuffer()
        def limited(*args):
            raise BudgetExceeded('fixture provider request cap')
        buffer.create = limited
        report, _ = self.run_manual_pipeline(publisher=buffer)
        self.assertEqual(report['status'], 'capacity_or_budget_limited')
        post = self.db.one('SELECT * FROM posts')
        self.assertEqual(post['status'], 'ready')
        self.assertIsNone(post['due_at'])
        self.assertIsNone(post['submitted_at'])
        self.assertEqual(self.db.paused()['paused'], 0)
        self.assert_no_calls()

    def test_random_daily_quiet_window_remains_the_original_plan(self):
        self.cfg['schedule'].update(mode='random_daily', daily_target=10, minimum_gap_minutes=45,
            random_seed='a' * 64, lookahead_hours=18)
        before = copy.deepcopy(self.cfg)
        buffer = FixtureBuffer()
        buffer.channel = self.publisher.channel
        buffer._x_account_id = self.publisher._x_account_id
        self.pipe.publisher = buffer
        with patch.object(self.pipe, 'generate', side_effect=AssertionError('manual run called AI generation')):
            report = self.pipe.run(NOW, manual_only=True)
        self.assertEqual(report['submitted'], 1)
        self.assertEqual(self.cfg, before)
        due = parse_date(self.db.one('SELECT due_at FROM posts')['due_at'])
        from zoneinfo import ZoneInfo
        local_due = due.astimezone(ZoneInfo(self.cfg['schedule']['timezone']))
        quiet = daily_quiet_window(local_due.date(), self.cfg)
        minute = local_due.hour * 60 + local_due.minute
        start = int(quiet['start'][:2]) * 60 + int(quiet['start'][3:])
        self.assertFalse(start <= minute < start + 300)
        self.assert_no_calls()


if __name__ == '__main__':
    unittest.main()
