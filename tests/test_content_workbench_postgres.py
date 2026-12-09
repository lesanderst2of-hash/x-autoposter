"""Native private-schema/RLS/CAS fixtures, never a remote production database."""

import importlib.util
import json
import os
from pathlib import Path
import unittest
import uuid
from datetime import timedelta
from urllib.parse import urlsplit

from test_system import NOW, NoNetwork, StubHTTP
from test_content_workbench import response
from xautoposter.ai import OpenAI
from xautoposter.config import load
from xautoposter.content_workbench import Store, WorkbenchError, export_existing_briefs, review_one_locked
from xautoposter.database import Database
from xautoposter.demo import FixtureAI, FixtureBuffer, news_fixtures
from xautoposter.pipeline import Pipeline
from xautoposter.quality import eligible_clusters

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.environ.get('TEST_DATABASE_URL') and importlib.util.find_spec('psycopg'),
                     'Needs disposable local PostgreSQL TEST_DATABASE_URL')
class ContentWorkbenchPostgresTests(unittest.TestCase):
    def setUp(self):
        import psycopg
        from psycopg import sql
        self.psycopg = psycopg
        url = os.environ['TEST_DATABASE_URL']
        parsed = urlsplit(url)
        if parsed.hostname not in ('127.0.0.1', 'localhost') or 'test' not in parsed.path:
            self.fail('This fixture only accepts a loopback test database')
        self.db = Database(url)
        self.addCleanup(self.db.close)
        tag = uuid.uuid4().hex
        self.core, self.studio = 'studio_core_' + tag, 'studio_rows_' + tag
        self.worker_role = 'studio_worker_' + tag
        self.db.conn.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(self.core)))
        self.db.conn.execute(sql.SQL('SET search_path TO {},pg_catalog').format(sql.Identifier(self.core)))
        self.db.initialize()
        migration = (ROOT / 'sql/content-workbench-install.sql').read_text()
        migration = migration.replace('SCHEMA xstudio', 'SCHEMA ' + self.studio)
        migration = migration.replace('SCHEMA IF NOT EXISTS xstudio', 'SCHEMA IF NOT EXISTS ' + self.studio)
        migration = migration.replace('search_path TO xstudio,', 'search_path TO ' + self.studio + ',')
        self.db.conn.execute(migration, prepare=False)
        original = self.db.execute
        self.db.execute = lambda query, params=(): original(query.replace('xstudio.', self.studio + '.'), params)
        self.db.conn.execute(sql.SQL('CREATE ROLE {} NOLOGIN INHERIT').format(sql.Identifier(self.worker_role)))
        self.db.conn.execute(sql.SQL('GRANT xstudio_reviewer TO {}').format(sql.Identifier(self.worker_role)))
        self.db.conn.execute(sql.SQL('GRANT USAGE ON SCHEMA {} TO {}').format(sql.Identifier(self.core), sql.Identifier(self.worker_role)))
        self.db.conn.execute(sql.SQL('GRANT SELECT,INSERT,UPDATE ON ALL TABLES IN SCHEMA {} TO {}').format(
            sql.Identifier(self.core), sql.Identifier(self.worker_role)))
        self.addCleanup(self.cleanup_fixture)
        self.store = Store(self.db)
        self.db.set_paused(False, 'native PG offline fixture', NOW)
        self.cfg = load()
        self.cfg['sources'] = []
        self.cfg['ai'].update(budget_limits_enabled=True, daily_budget_usd=10, monthly_budget_usd=100)
        news = news_fixtures(NOW, count=1)
        self.db.add_news(news, NOW)
        cluster = eligible_clusters(FixtureAI().rank(news, [], NOW), news, self.cfg, [])[0]
        self.raw = FixtureAI().compose([cluster], NOW)[0]
        self.review = FixtureAI().audit([self.raw], [], NOW)[0]
        self.transport = StubHTTP([response(self.review)])
        self.pipeline = Pipeline(self.cfg, self.db, None,
            OpenAI('unissued-native-pg-fixture', self.transport, self.db, self.cfg), FixtureBuffer(), NoNetwork())
        self.db.save_content_job(str(uuid.uuid4()), self.pipeline.content_config_hash(), 'complete',
            {'clusters': [cluster], 'writing_context': {}, 'content_strategy': {}}, NOW + timedelta(hours=2), NOW)
        self.assertEqual(export_existing_briefs(self.pipeline, NOW)['briefs_created'], 1)
        self.brief_id = self.db.one('SELECT id FROM xstudio.studio_briefs')['id']

    def cleanup_fixture(self):
        from psycopg import sql
        self.db.conn.execute('RESET ROLE')
        for name in (self.core, self.studio):
            self.db.conn.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(name)))
        self.db.conn.execute(sql.SQL('DROP ROLE {}').format(sql.Identifier(self.worker_role)))

    def as_role(self, role):
        from psycopg import sql
        self.db.conn.execute(sql.SQL('SET ROLE {}').format(sql.Identifier(role)))

    def save(self, **kw):
        return self.store.save(brief_id=self.brief_id, body=kw.pop('body', self.raw['body']),
            claims=self.raw['claims'], producer='console', operation_id=str(uuid.uuid4()), now=NOW, **kw)

    def test_editor_can_revise_and_submit_but_cannot_claim_approval_or_change_sources(self):
        self.as_role('xstudio_editor')
        row = self.save()
        edited = self.save(draft_id=row['id'], expected_revision=1, body=self.raw['body'] + ' What would you check?')
        self.assertEqual(edited['revision'], 2)
        self.store.submit(draft_id=row['id'], expected_revision=2, operation_id=str(uuid.uuid4()), now=NOW)
        self.assertEqual(self.store.current(row['id'])['status'], 'queued')
        forbidden = [
            ("UPDATE xstudio.studio_drafts SET status='approved' WHERE id=?", (row['id'],)),
            ('UPDATE xstudio.studio_drafts SET approval_post_id=? WHERE id=?', (str(uuid.uuid4()), row['id'])),
            ('UPDATE xstudio.studio_drafts SET audit_usage_id=? WHERE id=?', (str(uuid.uuid4()), row['id'])),
            ("UPDATE xstudio.studio_briefs SET brief_json='{}' WHERE id=?", (self.brief_id,)),
            ("UPDATE xstudio.studio_revisions SET body='replacement' WHERE draft_id=?", (row['id'],)),
            ('DELETE FROM xstudio.studio_drafts WHERE id=?', (row['id'],)),
        ]
        for query, params in forbidden:
            with self.subTest(query=query), self.assertRaises(self.psycopg.errors.InsufficientPrivilege):
                with self.db.transaction():
                    self.db.execute(query, params)
        with self.assertRaisesRegex(WorkbenchError, 'revision_conflict'):
            self.save(draft_id=row['id'], expected_revision=1)

    def test_native_audit_transaction_uses_publisher_and_review_role_membership(self):
        self.as_role('xstudio_editor')
        row = self.save()
        self.store.submit(draft_id=row['id'], expected_revision=1, operation_id=str(uuid.uuid4()), now=NOW)
        self.as_role(self.worker_role)
        with self.db.lock() as acquired:
            self.assertTrue(acquired)
            report = review_one_locked(self.pipeline, NOW, 'native-pg-synthetic-run',
                publication_slots=[NOW + timedelta(hours=1)])
        self.assertEqual(report['status'], 'approved')
        self.assertEqual(report['ai_calls'], 1)
        self.assertEqual(len(self.db.posts(['ready'])), 1)
        self.assertEqual(self.pipeline.publisher.create_calls, 0)
        self.assertEqual(self.store.current(row['id'])['audit_usage_id'], report['audit_usage_id'])
        self.assertEqual(json.loads(self.db.one("SELECT response_json FROM xstudio.studio_operations WHERE kind='audit'")['response_json'])['post_id'], report['post_id'])
        self.as_role('xstudio_editor')
        with self.assertRaisesRegex(WorkbenchError, 'draft_locked'):
            self.save(draft_id=row['id'], expected_revision=1)

    def test_all_private_tables_force_rls_and_reader_cannot_write(self):
        rows = self.db.rows('SELECT c.relname,c.relrowsecurity,c.relforcerowsecurity FROM pg_class c '
            'JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=? AND c.relkind=\'r\'', (self.studio,))
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(r['relrowsecurity'] and r['relforcerowsecurity'] for r in rows))
        self.as_role('xstudio_reader')
        self.assertEqual(len(self.db.rows('SELECT id FROM xstudio.studio_briefs')), 1)
        with self.assertRaises(self.psycopg.errors.InsufficientPrivilege):
            self.save()


class WorkbenchMigrationContractTests(unittest.TestCase):
    def test_reviewed_migration_matches_install_and_portable_schema(self):
        install = (ROOT / 'sql/content-workbench-install.sql').read_text()
        migration = (ROOT / 'supabase/migrations/20261023051738_chat_content_workbench_private.sql').read_text()
        self.assertEqual(install, migration)
        self.assertIn((ROOT / 'xautoposter/content_workbench_schema.sql').read_text(), install)
        self.assertNotIn('SECURITY DEFINER', install)
        self.assertNotIn(' TO anon', install)
        self.assertNotIn(' TO authenticated', install)
        self.assertNotIn('GRANT DELETE', install)
        self.assertIn('d.current_revision=studio_revisions.version', install)


if __name__ == '__main__':
    unittest.main()
