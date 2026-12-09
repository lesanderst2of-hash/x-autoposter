"""No-network manual selection -> immutable private draft contracts."""
import copy
import json
import tempfile
import unittest
import uuid
from datetime import timedelta
from unittest.mock import patch

from test_system import NOW, NoNetwork
from xautoposter.chat_selection import (SinglePublicRead, is_chat_pack,
    prepare_chat_sources, validate_chat_pack, validate_selection)
from xautoposter.config import load
from xautoposter.content_workbench import Store, WorkbenchError, _cluster
from xautoposter.database import Database
from xautoposter.demo import news_fixtures
from xautoposter.pipeline import Pipeline
from xautoposter.util import iso


class ChatSelectionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Database('sqlite:///' + tmp.name + '/test.sqlite', initialize=True)
        self.addCleanup(self.db.close)
        self.store = Store(self.db)
        self.store.initialize_local()
        self.cfg = load()
        self.news = news_fixtures(NOW, count=2)
        self.cfg['sources'] = [{'id': 'fixture', 'kind': 'rss', 'url': 'https://example.com/feed',
            'allowed_domains': ['example.com', 'fixture.example'], 'publisher': self.news[0]['publisher'],
            'trust': .95, 'primary': True, 'enabled': False}]
        self.db.set_paused(True, 'keep paused', NOW)
        self.db.add_news(self.news, NOW)
        # Any attempted model, publishing, or implicit collection fails the test.
        self.pipe = Pipeline(self.cfg, self.db, NoNetwork(), NoNetwork(), NoNetwork(), NoNetwork())
        self.selection = {'title': '先看清测量假设', 'content_type': 'ai_news',
            'news_ids': [self.news[0]['id']], 'reason': '用公开资料解释结果的适用范围。'}
        self.claims = [{'statement': '资料开放了卫星校准记录。', 'source_id': self.news[0]['id'],
            'quote': 'Atlas opened a public archive'}]

    def prepare(self, **kwargs):
        with self.db.lock() as acquired:
            self.assertTrue(acquired)
            return prepare_chat_sources(self.pipe, NOW, **kwargs)

    def brief(self):
        self.prepare()
        return self.db.one('SELECT * FROM studio_briefs')

    def save(self, **kwargs):
        return self.store.save(brief_id=self.brief()['id'], body='先看看测量假设，再理解结论。',
            claims=self.claims, producer='console', operation_id=str(uuid.uuid4()), now=NOW,
            selection=kwargs.pop('selection', self.selection), **kwargs)

    def test_raw_sources_need_no_rank_and_have_no_publication_authority(self):
        before = copy.deepcopy(self.cfg)
        report = self.prepare()
        self.assertEqual((report['ai_calls'], report['publications'], report['public_source_reads']), (0, 0, 0))
        row = self.db.one('SELECT * FROM studio_briefs')
        _, pack = self.store.brief(row['id'], NOW)
        self.assertEqual(pack['content_strategy']['api_rank'], 'not_requested')
        self.assertEqual(set(pack['cluster']), {'key', 'label', 'content_type', 'news_ids'})
        job = self.db.one('SELECT * FROM content_jobs')
        self.assertEqual(job['status'], 'complete')
        self.assertEqual(json.loads(job['payload_json'])['clusters'], [])
        self.assertEqual(self.db.one('SELECT COUNT(*) n FROM api_usage')['n'], 0)
        self.assertEqual(self.db.one('SELECT COUNT(*) n FROM posts')['n'], 0)
        self.assertEqual(self.db.paused()['paused'], 1)
        self.assertEqual(self.cfg, before)
        self.assertTrue(all(n['used'] == 0 and n['evaluated_at'] is None for n in self.db.rows('SELECT * FROM news')))

    def test_repeated_preparation_keeps_exact_expiry_and_record(self):
        self.prepare()
        before = self.db.one('SELECT * FROM studio_briefs')
        with self.db.lock():
            report = prepare_chat_sources(self.pipe, NOW + timedelta(minutes=1))
        self.assertEqual(report['briefs_existing'], 1)
        self.assertEqual(self.db.one('SELECT * FROM studio_briefs'), before)
        self.assertEqual(report['expires_at'], iso(self.pipe.news_expiry(self.news[0])))

    def test_same_sources_in_another_sql_order_do_not_duplicate_a_pack(self):
        self.prepare()
        rows = self.db.fresh_news(NOW - timedelta(hours=18), 50)
        with patch.object(self.db, 'fresh_news', return_value=list(reversed(rows))):
            report = self.prepare()
        self.assertEqual(report['briefs_existing'], 1)
        self.assertEqual(self.db.one('SELECT COUNT(*) n FROM content_jobs')['n'], 1)
        self.assertEqual(self.db.one('SELECT COUNT(*) n FROM studio_briefs')['n'], 1)

    def test_existing_source_job_conflict_is_not_overwritten(self):
        self.prepare()
        self.db.execute("UPDATE content_jobs SET status='discarded'")
        with self.assertRaisesRegex(WorkbenchError, 'manual_source_job_conflict'):
            self.prepare()
        self.assertEqual(self.db.one('SELECT status FROM content_jobs')['status'], 'discarded')

    def test_stale_or_future_sources_are_not_rejuvenated(self):
        for timestamp in [NOW - timedelta(days=2), NOW + timedelta(minutes=1)]:
            self.db.execute('UPDATE news SET published_at=?', (iso(timestamp),))
            self.assertEqual(self.prepare()['status'], 'no_fresh_sources')
        self.assertEqual(self.db.one('SELECT COUNT(*) n FROM studio_briefs')['n'], 0)

    def test_incomplete_sources_are_not_offered(self):
        self.db.execute("UPDATE news SET summary='short'")
        self.assertEqual(self.prepare()['status'], 'no_fresh_sources')

    def test_wrong_publisher_or_trust_is_not_offered(self):
        for column, value in [('publisher', 'Impersonated publisher'), ('trust', .2)]:
            self.db.execute(f'UPDATE news SET {column}=?', (value,))
            self.assertEqual(self.prepare()['status'], 'no_fresh_sources')

    def test_used_sources_are_not_recycled(self):
        self.db.execute('UPDATE news SET used=1')
        self.assertEqual(self.prepare()['status'], 'no_fresh_sources')

    def test_explicit_ids_do_not_claim_other_sources(self):
        self.prepare(news_ids=[self.news[1]['id']])
        pack = json.loads(self.db.one('SELECT brief_json FROM studio_briefs')['brief_json'])
        self.assertEqual([n['id'] for n in pack['news']], [self.news[1]['id']])

    def test_invalid_or_duplicate_ids_rejected(self):
        for ids in [[], [self.news[0]['id']] * 2, ['']]:
            with self.assertRaisesRegex(WorkbenchError, 'invalid_source_ids'):
                self.prepare(news_ids=ids)

    def test_public_read_requires_explicit_opt_in_and_public_catalogue_source(self):
        for kwargs in [{'source_id': 'fixture'}, {'read_public_once': True},
                       {'source_id': 'missing', 'read_public_once': True, 'http': NoNetwork()}]:
            with self.assertRaises(WorkbenchError):
                self.prepare(**kwargs)
        self.cfg['sources'][0]['token_env'] = 'DO_NOT_READ'
        with self.assertRaisesRegex(WorkbenchError, 'public_source_not_available'):
            self.prepare(source_id='fixture', read_public_once=True, http=NoNetwork())

    def test_public_transport_permits_one_exact_get_without_credentials_or_retries(self):
        class Public:
            calls = []
            def request(self, url, **kwargs):
                self.calls.append((url, kwargs))
                return b'{}', {}
        http = Public()
        single = SinglePublicRead(http, 'https://example.com/feed')
        self.assertEqual(single.json('https://example.com/feed', attempts=5), ({}, {}))
        self.assertEqual(http.calls, [('https://example.com/feed', {'safe_read': True, 'attempts': 1})])
        with self.assertRaises(WorkbenchError):
            single.request('https://example.com/feed')
        for kwargs in [{'headers': {'Authorization': 'not-issued'}}, {'payload': {}}, {}]:
            guarded = SinglePublicRead(http, 'https://example.com/feed')
            with self.assertRaises(WorkbenchError):
                guarded.request('https://different.example/path', **kwargs)
        self.assertEqual(len(http.calls), 1)

    def test_one_explicit_public_read_uses_existing_converter_only(self):
        class Public:
            calls = 0
            def request(self, url, **kwargs):
                self.calls += 1
                self.kwargs = kwargs
                return b'<rss version="2.0"><channel><item><title>Official fresh release</title><link>https://example.com/new</link><description>A complete official public explanation with enough factual source text to inspect.</description><pubDate>Tue, 06 Oct 2026 00:00:00 GMT</pubDate></item></channel></rss>', {}
        http = Public()
        # Fake parser output only; network/conversion authority is still bounded.
        with patch('xautoposter.collectors.Collector.convert_with_reason', return_value=(None, 'old')), \
             patch('xautoposter.collectors.validate_url'):
            report = self.prepare(source_id='fixture', read_public_once=True, http=http)
        self.assertEqual(report['status'], 'no_fresh_sources')
        self.assertEqual(http.calls, 1)
        self.assertEqual(http.kwargs['attempts'], 1)
        self.assertEqual(self.db.one('SELECT COUNT(*) n FROM studio_briefs')['n'], 0)

    def test_explicit_public_source_can_prepare_fresh_evidence_without_an_api_rank(self):
        from email.utils import format_datetime
        class Public:
            calls = 0

            def request(inner, url, **kwargs):
                inner.calls += 1
                self.assertEqual(kwargs, {'safe_read': True, 'attempts': 1})
                body = ('<rss version="2.0"><channel><item><title>Fresh official source</title>'
                    '<link>https://example.com/fresh</link><description>Public official source text '
                    'with enough concrete detail to inspect without making up factual claims.</description>'
                    '<pubDate>' + format_datetime(NOW - timedelta(minutes=5)) + '</pubDate>'
                    '</item></channel></rss>')
                return body.encode(), {}
        http = Public()
        with patch('xautoposter.collectors.validate_url'):
            result = self.prepare(source_id='fixture', read_public_once=True, http=http)
        self.assertEqual(result['status'], 'source_pack_prepared')
        self.assertEqual(result['sources'], 1)
        self.assertEqual(http.calls, 1)
        self.assertEqual(result['ai_calls'], 0)
        self.assertFalse(self.cfg['sources'][0]['enabled'])
        pack = json.loads(self.db.one('SELECT brief_json FROM studio_briefs')['brief_json'])
        self.assertEqual(pack['news'][0]['url'], 'https://example.com/fresh')
        self.assertEqual(pack['content_strategy']['eligibility'], 'source_only')
        self.assertEqual(self.db.one('SELECT COUNT(*) n FROM api_usage')['n'], 0)

    def test_x_sources_reuse_validated_durable_handoff_without_collection_or_paid_rank(self):
        import test_x_cli_tracking as fixture
        from xautoposter import x_cli_tracking as cli
        moment = fixture.NOW
        settings = fixture.config()
        self.cfg['x_tracking'] = settings['x_tracking']
        self.cfg['sources'].append(settings['sources'][0])
        with patch.object(cli, 'now_utc', return_value=moment):
            report = cli.collect_cli_sample(self.cfg, fixture.Reader(), moment)
        self.assertEqual(report['status'], 'sampled')
        self.db.start_run('offline-x-snapshot', 'x-agent-reach:offline', moment)
        self.db.finish_run('offline-x-snapshot', 'x_agent_reach_complete', moment, {'x_trends': report})
        news, _ = cli.cli_report_to_news(report, self.cfg, moment)
        self.assertTrue(news)
        self.db.add_news(news, moment)
        with self.db.lock():
            result = prepare_chat_sources(self.pipe, moment, news_ids=[news[0]['id']])
        self.assertEqual(result['status'], 'source_pack_prepared')
        pack = json.loads(self.db.one('SELECT brief_json FROM studio_briefs')['brief_json'])
        self.assertEqual(pack['news'][0]['x_context']['author_handle'], 'fixture')
        self.assertEqual(pack['news'][0]['publisher'], 'X公开作者:22222')
        self.assertEqual(pack['news'][0]['published_at'], news[0]['published_at'])
        self.assertEqual(result['public_source_reads'], 0)
        self.assertEqual(result['ai_calls'], 0)
        original = self.db.one('SELECT * FROM studio_briefs')
        with self.db.lock():
            stale = prepare_chat_sources(self.pipe, moment + timedelta(hours=4), news_ids=[news[0]['id']])
        self.assertEqual(stale['status'], 'no_fresh_sources')
        self.assertEqual(self.db.one('SELECT * FROM studio_briefs'), original)

    def test_selection_must_reference_exact_sources_and_cannot_import_authority(self):
        for bad in [{**self.selection, 'value_score': 100}, {**self.selection, 'news_ids': ['other']},
                    {**self.selection, 'content_type': 'native_quote'}, {**self.selection, 'reason': ''},
                    {**self.selection, 'title': 'bad\x00title'}]:
            with self.assertRaises(WorkbenchError):
                validate_selection(bad, self.news)

    def test_source_pack_rejects_fake_scores(self):
        pack = json.loads(self.brief()['brief_json'])
        pack['cluster']['value_score'] = 100
        with self.assertRaises(WorkbenchError):
            validate_chat_pack(pack)
        self.assertFalse(is_chat_pack({'content_strategy': []}))

    def test_save_retains_selection_with_immutable_revision_but_never_approval(self):
        row = self.save()
        self.assertEqual(row['status'], 'editing')
        receipt = json.loads(self.db.one('SELECT response_json FROM studio_operations')['response_json'])
        self.assertEqual(receipt['selection'], self.selection)
        self.assertEqual(receipt['selection_origin'], 'owner_chat_import')
        self.assertEqual(self.db.one('SELECT COUNT(*) n FROM api_usage')['n'], 0)
        self.assertEqual(self.db.one('SELECT COUNT(*) n FROM posts')['n'], 0)

    def test_save_without_choice_or_with_invented_evidence_stops(self):
        with self.assertRaisesRegex(WorkbenchError, 'manual_selection_invalid'):
            self.save(selection=None)
        self.claims[0]['quote'] = 'This statement was invented without any evidence'
        with self.assertRaisesRegex(WorkbenchError, 'manual_selection_evidence_invalid'):
            self.save()
        self.assertEqual(self.db.one('SELECT COUNT(*) n FROM studio_drafts')['n'], 0)

    def test_unselected_evidence_cannot_be_attributed_to_selected_topic(self):
        self.claims[0] = {'statement': 'other fact', 'source_id': self.news[1]['id'],
            'quote': self.news[1]['summary']}
        with self.assertRaisesRegex(WorkbenchError, 'manual_selection_evidence_invalid'):
            self.save()

    def test_manual_selection_never_queues_paid_audit_or_enters_legacy_rank_gate(self):
        row = self.save()
        with self.assertRaisesRegex(WorkbenchError, 'manual_chat_draft_only'):
            self.store.submit(draft_id=row['id'], expected_revision=1,
                operation_id=str(uuid.uuid4()), now=NOW)
        pack = json.loads(self.db.one('SELECT brief_json FROM studio_briefs')['brief_json'])
        with self.assertRaisesRegex(WorkbenchError, 'manual_chat_draft_only'):
            _cluster(self.pipe, pack, NOW)
        self.assertEqual(self.db.one('SELECT status FROM studio_drafts')['status'], 'editing')
        self.assertEqual(self.db.one('SELECT COUNT(*) n FROM api_usage')['n'], 0)
