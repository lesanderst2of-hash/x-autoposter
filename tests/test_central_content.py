"""Actual ledger reuse, immutable evidence and owner review invariants."""
import copy
import uuid
from datetime import timedelta

from test_system import Base, NOW
from xautoposter.central_content import ContentError, Store, fingerprint, validate_draft, central_policy_hash
from xautoposter.central_config import DEFAULT_CONFIG
from xautoposter.central_control import Store as ControlStore
from xautoposter.util import iso


class CentralContentTests(Base):
    def setUp(self):
        super().setUp()
        # Disposable state-contract fixture: preserve the SQLite file, transactions
        # and locking, without testing disk-flush durability in every content case.
        self.db.execute('PRAGMA synchronous=OFF')
        self.db.execute('PRAGMA journal_mode=MEMORY')
        self.store = Store(self.db)
        self.store.initialize_local()
        self.control = ControlStore(self.db)
        self.control.initialize_local()
        self.control.set_config(value=DEFAULT_CONFIG, expected_version=1, operation_id=str(uuid.uuid4()), now=NOW)
        self.control.apply_config(version=2, now=NOW)
        self.source = {'platform': 'zhihu', 'external_id': '123',
            'url': 'https://www.zhihu.com/question/123', 'title': '测试资料',
            'body': '这是一份离线测试的真实格式资料，仅用于验证版本和审核绑定。',
            'published_at': iso(NOW - timedelta(hours=1)), 'author': 'fixture',
            'metrics': {'likes': None, 'views': 120}}
        self.store.put_sources([self.source], NOW)
        self.store.put_topic('event:1', '测试主题', {'source_ids': ['zhihu:123']}, NOW)
        self.evidence = self.store.freeze_evidence('event:1', 1, ['zhihu:123'], NOW)
        self.claims = [{'statement': '资料用于测试', 'source_id': 'zhihu:123',
                        'quote': '仅用于验证版本和审核绑定'}]

    def draft(self, **kw):
        return self.store.save_draft(evidence_id=self.evidence['id'], body='资料提出了一个值得讨论的问题。',
            hashtags=['#测试'], claims=self.claims, config_hash='a'*64, now=NOW, **kw)

    def audit(self, row):
        self.store.audit(row['id'], row['revision'], {'passed': True, 'provider': 'independent-fixture'},
                         central_policy_hash(self.pipeline, self.control.config_state()['applied']), NOW)

    def approve(self, row):
        receipt = self.control.enqueue_task(kind='approve_draft', payload={'draft_id': row['id'],
            'expected_revision': row['revision'], 'account_id': 'fixture', 'channel_id': 'fixture'},
            actor='owner@example.com', operation_id=str(uuid.uuid4()), now=NOW)
        task = self.control.claim(now=NOW, kinds=['approve_draft'])
        self.assertEqual(task['id'], receipt['task_id'])
        result = self.store.approve(row['id'], row['revision'], owner='owner@example.com',
            command_task_id=task['id'], lease_token=task['lease_token'],
            policy_hash=central_policy_hash(self.pipeline, self.control.config_state()['applied']), target={'account_id': 'fixture', 'channel_id': 'fixture'}, now=NOW)
        self.control.finish_result(task_id=task['id'], lease_token=task['lease_token'], now=NOW, result=result)
        return result

    def test_metrics_are_snapshots_and_text_edits_create_revision(self):
        new = copy.deepcopy(self.source)
        new['metrics']['views'] = 200
        self.assertEqual(self.store.put_sources([new], NOW + timedelta(minutes=1))['unchanged'], 1)
        self.assertEqual(self.db.one('SELECT COUNT(*) AS n FROM central_metric_snapshots')['n'], 2)
        new['body'] += '新增内容。'
        self.assertEqual(self.store.put_sources([new], NOW + timedelta(minutes=2))['revised'], 1)
        self.assertEqual(self.store.sources()[0]['revision'], 2)
        with self.assertRaisesRegex(ContentError, 'source_changed'):
            self.store.evidence(self.evidence['id'], NOW)

    def test_legacy_zhihu_same_number_different_resource_cannot_overwrite_source(self):
        other = {**self.source, 'url': 'https://www.zhihu.com/question/999/answer/123', 'content_type': 'answer'}
        with self.assertRaisesRegex(ContentError, '^source_identity_conflict$'):
            self.store.put_sources([other], NOW + timedelta(minutes=1))
        self.assertEqual(self.db.one('SELECT current_revision FROM central_sources WHERE id=?', ('zhihu:123',))['current_revision'], 1)
        self.assertEqual(self.store.evidence(self.evidence['id'], NOW)['sources'][0]['url'], self.source['url'])

    def test_typed_zhihu_same_number_keeps_question_and_answer_separate(self):
        self.store.put_sources([{**self.source, 'external_id': 'question:123', 'content_type': 'question'},
            {**self.source, 'external_id': 'answer:123', 'content_type': 'answer',
             'url': 'https://www.zhihu.com/question/999/answer/123'}], NOW)
        self.assertEqual(self.db.one('SELECT COUNT(*) AS n FROM central_sources')['n'], 3)

    def test_source_identity_is_platform_specific_and_url_validated(self):
        new = {**self.source, 'platform': 'x'}
        with self.assertRaisesRegex(ContentError, 'source_platform_url_mismatch'):
            self.store.put_sources([new], NOW)
        self.assertEqual(self.db.one('SELECT COUNT(*) AS n FROM central_sources')['n'], 1)

    def test_missing_timestamp_is_preserved_but_cannot_generate_factual_evidence(self):
        self.store.put_sources([{**self.source, 'external_id': '456', 'published_at': None}], NOW)
        with self.assertRaisesRegex(ContentError, 'source_date_unknown'):
            self.store.freeze_evidence('event:1', 1, ['zhihu:456'], NOW)

    def test_topic_revision_changes_invalidate_evidence(self):
        self.store.put_topic('event:1', '修订主题', {}, NOW, expected_revision=1)
        with self.assertRaisesRegex(ContentError, 'topic_changed'):
            self.store.evidence(self.evidence['id'], NOW)
        with self.assertRaisesRegex(ContentError, 'revision_conflict'):
            self.store.put_topic('event:1', '错误版本', {}, NOW, expected_revision=1)

    def test_draft_uses_existing_workbench_tables_and_tags_separate(self):
        row = self.draft()
        self.assertEqual(self.db.one('SELECT COUNT(*) AS n FROM studio_drafts')['n'], 1)
        self.assertEqual(row['hashtags'], ['#测试'])
        self.assertTrue(row['text'].endswith('#测试'))
        self.assertEqual(self.db.one('SELECT COUNT(*) AS n FROM posts')['n'], 0)

    def test_edit_invalidates_audit_and_cas_preserves_current(self):
        row = self.draft()
        self.audit(row)
        changed = self.draft(draft_id=row['id'], expected_revision=1)
        self.assertEqual(changed['revision'], 2)
        with self.assertRaisesRegex(ContentError, 'matching_independent_audit_required'):
            self.approve(changed)
        with self.assertRaisesRegex(ContentError, 'revision_conflict'):
            self.draft(draft_id=row['id'], expected_revision=1)
        self.assertEqual(self.store.current(row['id'])['revision'], 2)

    def test_approval_requires_independent_result_and_inserts_original_ready(self):
        row = self.draft()
        with self.assertRaisesRegex(ContentError, 'matching_independent_audit_required'):
            self.approve(row)
        self.audit(row)
        receipt = self.approve(row)
        post = self.db.one('SELECT * FROM posts WHERE id=?', (receipt['post_id'],))
        self.assertEqual(post['status'], 'ready')
        self.assertEqual(post['review_mode'], 'owner_manual')
        self.assertIsNone(post['quality_score'])
        self.assertIsNone(post['value_score'])
        self.assertEqual(self.store.current(row['id'])['status'], 'approved')
        with self.assertRaisesRegex(ContentError, 'revision_conflict'):
            self.draft(draft_id=row['id'], expected_revision=1)

    def test_required_image_never_silently_enters_text_inventory(self):
        row = self.draft(image_policy='required')
        self.audit(row)
        with self.assertRaisesRegex(ContentError, 'required_image_not_ready'):
            self.approve(row)
        self.assertEqual(self.db.one('SELECT COUNT(*) AS n FROM posts')['n'], 0)

    def test_tags_and_cjk_length_and_exact_source_quotes(self):
        with self.assertRaisesRegex(ContentError, 'platform_length_exceeded'):
            validate_draft('汉'*141, [], self.claims, self.evidence['sources'])
        with self.assertRaisesRegex(ContentError, 'invalid_draft_content'):
            validate_draft('短文', ['#a', '#b', '#c'], self.claims, self.evidence['sources'])
        with self.assertRaisesRegex(ContentError, 'claim_quote_not_in_source'):
            validate_draft('短文', [], [{**self.claims[0], 'quote': '原文不存在这句'}], self.evidence['sources'])

    def test_cursor_expiry_preserves_bounded_session(self):
        self.store.save_cursor('x:query', {'cursor': 'abc'}, NOW, ttl_seconds=30)
        self.assertEqual(self.store.cursor('x:query', NOW), {'cursor': 'abc'})
        self.assertIsNone(self.store.cursor('x:query', NOW + timedelta(seconds=31)))

    def test_inventory_only_never_runs_generation_or_legacy_bridges(self):
        self.seed(1)
        self.pipeline.generate = lambda *a, **k: self.fail('generation was invoked')
        result = self.pipeline.run(NOW, run_id=str(uuid.uuid4()), inventory_only=True)
        self.assertEqual(result['submitted'], 1)
        self.assertEqual(self.ai.calls, 0)
        self.assertNotIn('content_workbench', result)
        self.assertNotIn('manual_publication', result)

    def test_approval_preflight_fails_after_source_edit_and_target_mismatch(self):
        row = self.draft()
        self.audit(row)
        result = self.approve(row)
        post = self.db.one('SELECT p.*,t.label AS topic_label FROM posts p JOIN topics t ON t.id=p.topic_id WHERE p.id=?', (result['post_id'],))
        self.assertIsNotNone(self.pipeline.post_policy_reason(post, NOW))
        self.buffer.channel = 'fixture'
        self.buffer._x_account_id = 'fixture'
        self.assertIsNone(self.pipeline.post_policy_reason(post, NOW))
        self.store.put_sources([{**self.source, 'body': '来源编辑后已变更。'}], NOW + timedelta(minutes=1))
        self.assertIsNotNone(self.pipeline.post_policy_reason(post, NOW))

    def test_integrity_hash_is_canonical(self):
        self.assertEqual(fingerprint({'a': 1, 'b': 2}), fingerprint({'b': 2, 'a': 1}))
