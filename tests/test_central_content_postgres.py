"""Disposable PostgreSQL content ledger and private-role round-trip."""
import importlib.util
import os
from pathlib import Path
import unittest
from urllib.parse import urlsplit
import uuid

from test_system import NOW
from xautoposter.central_content import Store
from xautoposter.central_control import Store as ControlStore
from xautoposter.database import Database
from xautoposter.util import iso

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.environ.get('TEST_DATABASE_URL') and importlib.util.find_spec('psycopg'),
                     'Needs disposable local PostgreSQL TEST_DATABASE_URL')
class CentralContentPostgresTests(unittest.TestCase):
    def setUp(self):
        import psycopg
        from psycopg import sql
        self.psycopg, self.sql = psycopg, sql
        self.url = os.environ['TEST_DATABASE_URL']
        parsed = urlsplit(self.url)
        if parsed.hostname not in {'127.0.0.1', 'localhost'} or 'test' not in parsed.path:
            self.fail('Disposable loopback test database required')
        self.db = Database(self.url)
        self.addCleanup(self.db.close)
        suffix = uuid.uuid4().hex
        self.control, self.studio, self.core = [p + suffix for p in ('cc_', 'cs_', 'cp_')]
        self.roles = [self.control + '_' + r for r in ('reader', 'operator', 'worker')]
        self.sroles = [self.studio + '_' + r for r in ('reader', 'editor', 'reviewer')]
        self.addCleanup(self.cleanup_fixture)
        self.db.conn.execute(self.sql.SQL('CREATE SCHEMA {}').format(self.sql.Identifier(self.core)))
        self.db.conn.execute(self.sql.SQL('SET search_path TO {}').format(self.sql.Identifier(self.core)))
        self.db.initialize()
        for name in ('central-control-install.sql', 'content-workbench-install.sql', 'central-content-install.sql'):
            text = (ROOT / 'sql' / name).read_text().replace('xcontrol', self.control).replace('xstudio', self.studio).replace('xautoposter', self.core)
            self.db.conn.execute(text, prepare=False)
        self.store = Store(self.db)
        self.store.prefix = self.control + '.'
        self.store.drafts.prefix = self.studio + '.'
        self.store.core_prefix = self.core + '.'

    def cleanup_fixture(self):
        self.db.conn.execute('RESET ROLE')
        for schema in (self.control, self.studio, self.core):
            self.db.conn.execute(self.sql.SQL('DROP SCHEMA IF EXISTS {} CASCADE').format(self.sql.Identifier(schema)))
        for role in self.roles + self.sroles:
            self.db.conn.execute(self.sql.SQL('DROP ROLE IF EXISTS {}').format(self.sql.Identifier(role)))

    def test_worker_roundtrip_reader_and_operator_cannot_change_content(self):
        self.db.conn.execute(self.sql.SQL('SET ROLE {}').format(self.sql.Identifier(self.roles[2])))
        source = {'platform': 'x', 'external_id': '123', 'url': 'https://x.com/test/status/123',
                  'title': 'fixture', 'body': 'A fixed original source body for offline verification.',
                  'published_at': iso(NOW), 'metrics': {'likes': None}}
        self.assertEqual(self.store.put_sources([source], NOW)['new'], 1)
        self.store.put_topic('test:event', 'Test', {'source_ids': ['x:123']}, NOW)
        evidence = self.store.freeze_evidence('test:event', 1, ['x:123'], NOW)
        draft = self.store.save_draft(evidence_id=evidence['id'], body='A test post.', hashtags=['#test'],
            claims=[{'statement': 'A fixed source', 'source_id': 'x:123', 'quote': 'fixed original source'}],
            config_hash='a'*64, now=NOW)
        self.assertEqual(draft['revision'], 1)
        self.store.audit(draft['id'], 1, {'passed': True}, 'b'*64, NOW)
        self.db.conn.execute('RESET ROLE')
        self.db.conn.execute(self.sql.SQL('SET ROLE {}').format(self.sql.Identifier(self.roles[1])))
        control = ControlStore(self.db)
        control.prefix = self.control + '.'
        control.enqueue_task(kind='approve_draft', payload={'draft_id': draft['id'], 'expected_revision': 1,
            'account_id': 'fixture', 'channel_id': 'fixture'}, actor='owner@example.com',
            operation_id=str(uuid.uuid4()), now=NOW)
        self.db.conn.execute('RESET ROLE')
        self.db.conn.execute(self.sql.SQL('SET ROLE {}').format(self.sql.Identifier(self.roles[2])))
        task = control.claim(now=NOW, kinds=['approve_draft'])
        receipt = self.store.approve(draft['id'], 1, owner='owner@example.com', policy_hash='b'*64,
            command_task_id=task['id'], lease_token=task['lease_token'],
            target={'account_id': 'fixture', 'channel_id': 'fixture'}, now=NOW)
        post = self.db.one(f'SELECT status,review_mode,quality_score FROM {self.core}.posts WHERE id=?', (receipt['post_id'],))
        self.assertEqual(post['status'], 'ready')
        self.assertEqual(post['review_mode'], 'owner_manual')
        self.assertIsNone(post['quality_score'])
        for role in self.roles[:2]:
            self.db.conn.execute('RESET ROLE')
            self.db.conn.execute(self.sql.SQL('SET ROLE {}').format(self.sql.Identifier(role)))
            self.assertEqual(len(self.store.sources()), 1)
            with self.assertRaises(self.psycopg.errors.InsufficientPrivilege):
                with self.db.transaction():
                    self.db.execute(f'UPDATE {self.control}.central_sources SET status=\'deleted\'')
            with self.assertRaises(self.psycopg.errors.InsufficientPrivilege):
                with self.db.transaction():
                    self.db.execute(f'UPDATE {self.studio}.studio_drafts SET status=\'approved\'')

    def test_explicit_install_repeats_without_widening_public_roles(self):
        text = (ROOT / 'sql/central-content-install.sql').read_text().replace('xcontrol', self.control).replace('xstudio', self.studio).replace('xautoposter', self.core)
        self.db.conn.execute(text, prepare=False)
        rows = self.db.rows('SELECT relname,relrowsecurity,relforcerowsecurity FROM pg_class '
            'WHERE relnamespace=(SELECT oid FROM pg_namespace WHERE nspname=?) AND relkind=\'r\'', (self.control,))
        self.assertTrue(all(r['relrowsecurity'] and r['relforcerowsecurity'] for r in rows))
