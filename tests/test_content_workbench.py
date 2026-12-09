"""Offline source -> owner revision -> independent audit -> ready queue contracts."""

import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
import uuid
from datetime import timedelta
from unittest.mock import patch

from test_system import NOW, NoNetwork, StubHTTP
from xautoposter.ai import OpenAI
from xautoposter.cli import main
from xautoposter.config import load
from xautoposter.content_workbench import (Store, WorkbenchError, encoded, export_existing_briefs,
    review_one_locked, sha, worker_bridge)
from xautoposter.database import Database
from xautoposter.demo import FixtureAI, FixtureBuffer, news_fixtures
from xautoposter.pipeline import Pipeline
from xautoposter.quality import eligible_clusters


def response(review):
    return {'status': 'completed', 'usage': {'input_tokens': 1000, 'output_tokens': 100,
            'input_tokens_details': {'cached_tokens': 0, 'cache_write_tokens': 0}},
            'output': [{'type': 'message', 'content': [{'type': 'output_text',
                       'text': json.dumps({'reviews': [review]})}]}]}


class ContentWorkbenchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Database('sqlite:///' + self.tmp.name + '/fixture.sqlite', initialize=True)
        self.addCleanup(self.db.close)
        self.store = Store(self.db)
        self.store.initialize_local()
        self.cfg = load()
        self.cfg['sources'] = []
        self.cfg['ai'].update(budget_limits_enabled=True, daily_budget_usd=10, monthly_budget_usd=100)
        self.db.set_paused(False, 'offline fixture', NOW)
        self.news = news_fixtures(NOW, count=1)
        self.db.add_news(self.news, NOW)
        self.cluster = eligible_clusters(FixtureAI().rank(self.news, [], NOW), self.news, self.cfg, [])[0]
        self.raw_draft = FixtureAI().compose([self.cluster], NOW)[0]
        self.review = FixtureAI().audit([self.raw_draft], [], NOW)[0]
        self.http = StubHTTP([response(self.review)])
        self.ai = OpenAI('unissued-offline-studio-fixture', self.http, self.db, self.cfg)
        self.buffer = FixtureBuffer()
        self.pipeline = Pipeline(self.cfg, self.db, None, self.ai, self.buffer, NoNetwork())
        self.job_id = str(uuid.uuid4())
        self.seed_job()
        self.enabled = {'CONTENT_WORKBENCH_ENABLED': 'true', 'CONTENT_WORKBENCH_REVIEW_ENABLED': 'true'}
        self.slot = NOW + timedelta(hours=1)

    def seed_job(self, status='complete', clusters=None):
        self.db.save_content_job(self.job_id, self.pipeline.content_config_hash(), status,
            {'clusters': clusters if clusters is not None else [self.cluster],
             'writing_context': {}, 'content_strategy': {}}, NOW + timedelta(hours=2), NOW)

    def export(self):
        result = export_existing_briefs(self.pipeline, NOW)
        self.assertEqual(result['briefs_created'], 1)
        return self.db.one('SELECT * FROM studio_briefs')['id']

    def draft(self, *, submit=True, body=None, claims=None):
        brief_id = self.export()
        row = self.store.save(brief_id=brief_id, body=body or self.raw_draft['body'],
            claims=self.raw_draft['claims'] if claims is None else claims, producer='chatgpt',
            operation_id=str(uuid.uuid4()), now=NOW)
        if submit:
            self.store.submit(draft_id=row['id'], expected_revision=row['revision'],
                              operation_id=str(uuid.uuid4()), now=NOW)
        return row

    def review_one(self, now=NOW):
        with self.db.lock() as acquired:
            self.assertTrue(acquired)
            return review_one_locked(self.pipeline, now, 'synthetic-workbench-run', publication_slots=[self.slot])

    def test_complete_rejected_generation_sources_export_without_reopening_job_or_calls(self):
        before = self.db.one('SELECT * FROM content_jobs')
        brief_id = self.export()
        again = export_existing_briefs(self.pipeline, NOW)
        self.assertEqual(again['briefs_existing'], 1)
        self.assertEqual(self.db.one('SELECT * FROM content_jobs'), before)
        self.assertEqual(self.http.calls, [])
        self.assertEqual(self.buffer.create_calls, 0)
        row, payload = self.store.brief(brief_id, NOW)
        self.assertEqual(payload['cluster']['value_score'], self.cluster['value_score'])
        self.assertEqual(row['source_digest'], sha(row['brief_json']))
        self.assertEqual(payload['news'], self.news)

    def test_collected_unranked_sources_not_falsely_scored(self):
        self.db.save_content_job(self.job_id, self.pipeline.content_config_hash(), 'collected',
            {'news': self.news}, NOW + timedelta(hours=1), NOW)
        self.assertEqual(export_existing_briefs(self.pipeline, NOW)['briefs_created'], 0)
        self.assertEqual(self.http.calls, [])

    def test_incomplete_source_not_exported(self):
        bad = copy.deepcopy(self.cluster)
        bad['news'][0]['summary'] = ''
        self.seed_job(clusters=[bad])
        result = export_existing_briefs(self.pipeline, NOW)
        self.assertEqual((result['briefs_created'], result['candidates_rejected']), (0, 1))

    def test_rank_gate_not_replaced_by_chatgpt_claims(self):
        bad = copy.deepcopy(self.cluster)
        bad['value_score'] = 0
        self.seed_job(clusters=[bad])
        self.assertEqual(export_existing_briefs(self.pipeline, NOW)['briefs_created'], 0)

    def test_empty_claims_can_save_but_not_submit(self):
        row = self.draft(submit=False, claims=[])
        with self.assertRaisesRegex(WorkbenchError, 'claims_incomplete'):
            self.store.submit(draft_id=row['id'], expected_revision=1, operation_id=str(uuid.uuid4()), now=NOW)
        self.assertEqual(self.store.current(row['id'])['status'], 'editing')

    def test_source_override_or_invented_quote_not_accepted(self):
        row = self.draft(submit=False, claims=[{**self.raw_draft['claims'][0], 'quote': 'not in this original source'}])
        with self.assertRaisesRegex(WorkbenchError, 'claims_incomplete'):
            self.store.submit(draft_id=row['id'], expected_revision=1, operation_id=str(uuid.uuid4()), now=NOW)
        with self.assertRaisesRegex(WorkbenchError, 'unknown_source'):
            self.store.save(brief_id=self.store.current(row['id'])['brief_id'], draft_id=row['id'], expected_revision=1,
                body='changed', claims=[{**self.raw_draft['claims'][0], 'source_id': 'invented'}],
                producer='console', operation_id=str(uuid.uuid4()), now=NOW)

    def test_cas_idempotency_and_queued_edit_invalidates_review(self):
        row = self.draft()
        brief_id = self.store.current(row['id'])['brief_id']
        op = str(uuid.uuid4())
        args = dict(brief_id=brief_id, draft_id=row['id'], expected_revision=1,
            body=self.raw_draft['body'] + ' A different final question?', claims=self.raw_draft['claims'],
            producer='console', operation_id=op, now=NOW)
        first = self.store.save(**args)
        self.assertEqual(first, self.store.save(**args))
        self.assertEqual((first['revision'], first['status']), (2, 'editing'))
        self.assertEqual(len(self.db.rows('SELECT * FROM studio_revisions')), 2)
        with self.assertRaisesRegex(WorkbenchError, 'idempotency_conflict'):
            self.store.save(**{**args, 'body': 'different'})
        with self.assertRaisesRegex(WorkbenchError, 'revision_conflict'):
            self.store.save(**{**args, 'operation_id': str(uuid.uuid4())})
        self.assertEqual(self.review_one()['status'], 'empty')
        self.assertEqual(self.http.calls, [])

    def test_pass_uses_real_adapter_receipt_inserts_ready_without_publication(self):
        row = self.draft()
        result = self.review_one()
        self.assertEqual((result['status'], result['ai_calls'], result['ready_created']), ('approved', 1, 1))
        post = self.db.one("SELECT * FROM posts WHERE status='ready'")
        self.assertIsNotNone(post)
        self.assertEqual(self.buffer.create_calls, 0)
        self.assertEqual(len(self.http.calls), 1)
        self.assertEqual(self.http.calls[0][1]['payload']['text']['format']['name'], 'audit')
        self.assertEqual(self.store.current(row['id'])['approval_post_id'], post['id'])
        receipt = self.db.one('SELECT * FROM api_usage WHERE id=?', (result['audit_usage_id'],))
        self.assertEqual(receipt['stage'], 'audit')
        self.assertEqual(receipt['result'], 'charged')
        origin = json.loads(post['evidence_json'])['content_origin']
        self.assertEqual(origin['producer'], 'chatgpt')
        self.assertEqual(origin['chat_cost_status'], 'unknown')
        self.assertEqual(self.review_one()['status'], 'empty')
        self.assertEqual(len(self.http.calls), 1)
        self.assertEqual(len(self.db.posts(['ready'])), 1)
        with self.assertRaisesRegex(WorkbenchError, 'draft_locked'):
            self.store.save(brief_id=self.store.current(row['id'])['brief_id'], draft_id=row['id'], expected_revision=1,
                body='Edit after adoption', claims=[], producer='console', operation_id=str(uuid.uuid4()), now=NOW)

    def test_low_audit_score_stays_unpublishable_and_keeps_charge(self):
        row = self.draft()
        self.http.responses = iter([response({**self.review, 'quality_score': 0})])
        result = self.review_one()
        self.assertEqual(result['reason'], 'independent_audit_rejected')
        self.assertEqual(self.store.current(row['id'])['status'], 'rejected')
        self.assertEqual(self.db.posts(['ready']), [])
        self.assertEqual(self.db.one('SELECT COUNT(*) AS n FROM api_usage')['n'], 1)

    def test_edit_after_rejection_clears_current_receipt_keeps_revision_and_operations(self):
        row = self.draft()
        self.http.responses = iter([response({**self.review, 'quality_score': 0})])
        result = self.review_one()
        old = self.store.current(row['id'])
        self.store.save(brief_id=old['brief_id'], draft_id=row['id'], expected_revision=1,
            body=self.raw_draft['body'] + ' What is missing?', claims=self.raw_draft['claims'],
            producer='console', operation_id=str(uuid.uuid4()), now=NOW)
        updated = self.store.current(row['id'])
        self.assertEqual(updated['current_revision'], 2)
        self.assertIsNone(updated['audit_usage_id'])
        self.assertIsNone(updated['reviewed_at'])
        history = self.db.one("SELECT response_json FROM studio_operations WHERE kind='audit'")
        self.assertEqual(json.loads(history['response_json'])['audit_usage_id'], result['audit_usage_id'])

    def test_timeout_keeps_reservation_and_blocks_retries(self):
        row = self.draft()
        self.http.responses = iter([TimeoutError('synthetic timeout')])
        result = self.review_one()
        self.assertEqual(result['status'], 'unknown')
        self.assertEqual(self.db.one('SELECT result FROM api_usage')['result'], 'reserved')
        self.assertEqual(self.review_one()['reason'], 'prior_audit_unconfirmed')
        self.assertEqual(len(self.http.calls), 1)
        old = self.store.current(row['id'])
        with self.assertRaisesRegex(WorkbenchError, 'draft_locked'):
            self.store.save(brief_id=old['brief_id'], draft_id=row['id'], expected_revision=1,
                body='Retry', claims=[], producer='console', operation_id=str(uuid.uuid4()), now=NOW)

    def test_crash_recovery_marks_unknown_without_model_call(self):
        row = self.draft()
        self.db.execute("UPDATE studio_drafts SET status='auditing' WHERE id=?", (row['id'],))
        self.assertEqual(self.review_one()['reason'], 'audit_interrupted')
        self.assertEqual(self.store.current(row['id'])['status'], 'unknown')
        self.assertEqual(self.http.calls, [])

    def test_budget_limit_does_not_send_or_invent_zero_charge(self):
        row = self.draft()
        self.cfg['ai'].update(daily_budget_usd=0, monthly_budget_usd=0)
        # Budget settings are deliberately part of frozen config: export is stale.
        result = self.review_one()
        self.assertEqual(result['reason'], 'policy_changed')
        self.assertEqual(self.http.calls, [])
        self.assertEqual(self.store.current(row['id'])['status'], 'rejected')

    def test_existing_ledger_spend_exhaustion_prevents_audit(self):
        self.draft()
        self.db.reserve_api('openai', 'existing', self.cfg['ai']['model'], 10, NOW)
        result = self.review_one()
        self.assertEqual(result['reason'], 'audit_budget_or_cooldown')
        self.assertEqual(self.http.calls, [])
        self.assertEqual(self.db.one('SELECT COUNT(*) AS n FROM api_usage')['n'], 1)

    def test_permission_failure_is_stopped(self):
        from xautoposter.transport import RemoteError
        row = self.draft()
        self.http.responses = iter([RemoteError('synthetic permission failure', status=401)])
        result = self.review_one()
        self.assertEqual(result['status'], 'rejected')
        self.assertEqual(self.store.current(row['id'])['status'], 'rejected')
        self.assertEqual(self.db.posts(['ready']), [])

    def test_rate_limit_preserves_existing_cooldown(self):
        from xautoposter.transport import RemoteError
        self.draft()
        self.http.responses = iter([RemoteError('synthetic rate limit', status=429)])
        self.assertEqual(self.review_one()['reason'], 'audit_rate_limited')
        self.assertTrue(self.db.cooldown('openai', NOW))
        self.assertEqual(len(self.http.calls), 1)

    def test_unverified_fixture_ai_cannot_create_ready(self):
        self.draft()
        self.pipeline.ai = FixtureAI()
        self.assertEqual(self.review_one()['reason'], 'auditor_unavailable')
        self.assertEqual(self.db.posts(['ready']), [])

    def test_missing_style_review_is_unknown_and_cannot_publish(self):
        self.draft()
        malformed = dict(self.review)
        del malformed['style_issue']
        self.http.responses = iter([response(malformed)])
        self.assertEqual(self.review_one()['status'], 'unknown')
        self.assertEqual(self.db.posts(['ready']), [])
        self.assertEqual(len(self.http.calls), 1)

    def test_other_pipeline_ready_post_blocks_same_brief_before_audit(self):
        self.draft()
        from xautoposter.util import digest, iso, normalize
        self.db.add_post({'id': str(uuid.uuid4()), 'topic_id': self.cluster['topic_id'],
            'topic_label': self.cluster['label'], 'text': 'Already produced separately',
            'text_hash': digest(normalize('Already produced separately')),
            'evidence_json': encoded({'news': self.news}), 'quality_score': 95, 'value_score': 90,
            'generated_at': iso(NOW), 'expires_at': iso(self.slot + timedelta(hours=1)),
            'status': 'ready', 'run_id': 'other-run', 'updated_at': iso(NOW),
            'news_ids': self.cluster['news_ids']}, NOW)
        self.assertEqual(self.review_one()['reason'], 'source_or_topic_no_longer_eligible')
        self.assertEqual(self.http.calls, [])
        self.assertEqual(len(self.db.posts(['ready'])), 1)

    def test_source_policy_or_body_tampering_fail_closed(self):
        row = self.draft()
        self.db.execute("UPDATE studio_briefs SET brief_json='{}'")
        self.assertEqual(self.review_one()['reason'], 'brief_integrity_failed')
        self.assertEqual(self.http.calls, [])
        self.assertEqual(self.store.current(row['id'])['status'], 'rejected')

    def test_pause_and_unavailable_slot_spend_nothing(self):
        self.draft()
        self.db.set_paused(True, 'owner fixture pause', NOW)
        self.assertEqual(self.review_one()['status'], 'paused')
        self.db.set_paused(False, 'fixture', NOW)
        with self.db.lock():
            self.assertEqual(review_one_locked(self.pipeline, NOW, 'fixture')['status'], 'no_available_slot')
        self.assertEqual(self.http.calls, [])

    def test_source_expiry_and_missing_context_do_not_call_auditor(self):
        self.draft()
        self.assertEqual(self.review_one(NOW + timedelta(hours=3))['status'], 'expired')
        self.assertEqual(self.http.calls, [])

    def test_default_disabled_does_not_even_require_schema_and_review_gate_is_separate(self):
        self.assertEqual(worker_bridge(self.pipeline, NOW, 'fixture', environ={})['status'], 'disabled')
        self.assertEqual(worker_bridge(self.pipeline, NOW, 'fixture',
            environ={'CONTENT_WORKBENCH_ENABLED': 'true'})['status'], 'manual_chat_only')
        self.assertEqual(self.http.calls, [])

    def test_worker_bridge_cannot_consume_a_paid_queue_with_legacy_flag_true(self):
        self.draft()
        report = worker_bridge(self.pipeline, NOW, 'fixture', environ=self.enabled,
                               publication_slots=[self.slot])
        self.assertEqual(report['status'], 'manual_chat_only')
        self.assertEqual(self.http.calls, [])
        self.assertEqual(self.db.one('SELECT status FROM studio_drafts')['status'], 'queued')
        self.assertEqual(self.db.one('SELECT COUNT(*) n FROM api_usage')['n'], 0)

    def test_disabled_cli_does_not_read_env_database_or_key(self):
        target = str(Path(self.tmp.name) / 'report.json')
        with patch.dict(os.environ, {}, clear=True), patch('xautoposter.cli.read_env') as read_env, \
                patch('xautoposter.cli.Database') as database:
            self.assertEqual(main(['content-workbench', 'export', '--report', target]), 0)
            read_env.assert_not_called()
            database.assert_not_called()
        self.assertEqual(json.loads(Path(target).read_text())['status'], 'disabled')

    def test_original_production_config_and_pause_unchanged(self):
        cfg = encoded(self.cfg)
        paused = self.db.paused()
        self.draft()
        self.review_one()
        self.assertEqual(encoded(self.cfg), cfg)
        self.assertEqual(self.db.paused(), paused)

    def test_natural_worker_keeps_chat_drafts_private_even_with_legacy_review_enabled(self):
        self.draft()
        self.cfg['schedule'].update(mode='fixed', max_per_run=1, lookahead_hours=2)
        # Exclude synthetic news from the unrelated automatic generation path.
        self.db.mark_evaluated([n['id'] for n in self.news], NOW)
        class EmptyCollector:
            errors = []
            diagnostics = []

            def collect(self, now):
                return []

        self.pipeline.collector = EmptyCollector()
        with patch.dict(os.environ, self.enabled, clear=False):
            result = self.pipeline.run(NOW)
        self.assertEqual(result['content_workbench']['status'], 'manual_chat_only')
        self.assertEqual(result['generated'], 0)
        self.assertEqual(result['submitted'], 0)
        self.assertEqual(self.http.calls, [])
        self.assertEqual(len(self.db.posts(['queued', 'ready'])), 0)
        self.assertEqual(self.db.one('SELECT status FROM studio_drafts')['status'], 'queued')
        self.assertEqual(self.cfg['schedule']['daily_target'], 10)
        with patch.dict(os.environ, self.enabled, clear=False):
            repeated = self.pipeline.run(NOW)
        self.assertEqual(repeated['status'], 'duplicate_task_skipped')
        self.assertEqual(self.buffer.create_calls, 0)


if __name__ == '__main__':
    unittest.main()
