"""Private source preparation through a genuine restricted PostgreSQL LOGIN.

Only disposable loopback test databases are accepted. Public JSON is synthetic;
the normal CLI, advisory lock, source converter and database writes are real.
"""
import copy
from datetime import UTC, datetime, timedelta
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit
import uuid

from test_central_runtime_postgres import ROLES, postgres_uri
from xautoposter.central_runtime import validate_worker_role
from xautoposter.cli import main
from xautoposter.collectors import validate_url
from xautoposter.config import load
from xautoposter.database import Database
from xautoposter.util import iso

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 1, tzinfo=UTC)
INSTALL = ROOT / 'sql/central-chat-source-prepare.sql'
MIGRATION = ROOT / 'supabase/migrations/20261031183842_central_chat_source_prepare.sql'
SOURCE_ID = 'llama-cpp-releases'


class PublicRelease:
    def __init__(self, source_url, *, published_at=None):
        self.url, self.calls = source_url, []
        self.item = {'tag_name': 'b-test-one',
            'html_url': 'https://github.com/ggml-org/llama.cpp/releases/tag/b-test-one',
            'body': 'Synthetic release evidence: add a documented local parser and its public test cases.',
            'published_at': iso(published_at or NOW - timedelta(hours=1)), 'prerelease': True}
        self.raw = json.dumps([self.item]).encode()

    def request(self, url, **kwargs):
        if self.calls or url != self.url or kwargs != {'safe_read': True, 'attempts': 1}:
            raise AssertionError('Only one exact unauthenticated public GET is permitted')
        self.calls.append((url, kwargs))
        return self.raw, {}


class SourcePreparationContractTests(unittest.TestCase):
    def test_reviewed_sql_matches_cli_generated_migration(self):
        self.assertEqual(INSTALL.read_text(), MIGRATION.read_text())

    def test_central_cli_does_not_fall_back_when_worker_url_is_missing(self):
        with patch.dict(os.environ, {'CONTENT_WORKBENCH_ENABLED': 'true',
                'CENTRAL_CONTROL_ENABLED': 'true', 'DATABASE_URL': 'never-open-the-admin-url'}, clear=True), \
                patch('xautoposter.cli.read_env'), patch('xautoposter.cli.Database') as connect, \
                patch('xautoposter.cli.HTTP') as http, self.assertLogs(level='ERROR') as logs:
            self.assertEqual(main(['--config', str(ROOT / 'config/settings.json'),
                'content-workbench', 'prepare-chat', '--source-id', SOURCE_ID, '--read-public-once']), 1)
        connect.assert_not_called()
        http.assert_not_called()
        self.assertTrue(any('CENTRAL_WORKER_DATABASE_URL' in line for line in logs.output))


@unittest.skipUnless(os.environ.get('TEST_DATABASE_URL') and importlib.util.find_spec('psycopg'),
                     'Needs disposable loopback PostgreSQL TEST_DATABASE_URL')
class SourcePreparationPostgresTests(unittest.TestCase):
    def setUp(self):
        import psycopg
        from psycopg import sql
        from psycopg.conninfo import conninfo_to_dict

        self.psycopg, self.sql = psycopg, sql
        url = os.environ['TEST_DATABASE_URL']
        parsed = urlsplit(url)
        if parsed.scheme not in ('postgres', 'postgresql') or parsed.hostname not in (
                '127.0.0.1', 'localhost') or 'test' not in parsed.path:
            self.fail('Only disposable loopback PostgreSQL test databases are accepted')
        self.cluster = psycopg.connect(url, autocommit=True)
        self.database, self.login = ['source_prepare_test_' + uuid.uuid4().hex for _ in range(2)]
        self.owner = self.worker = None
        self.created_database = self.created_login = False
        self.initial_roles = {r[0] for r in self.cluster.execute(
            'SELECT rolname FROM pg_roles WHERE rolname=ANY(%s)', (list(ROLES),))}
        self.addCleanup(self.cleanup_fixture)
        self.cluster.execute(sql.SQL('CREATE DATABASE {} TEMPLATE template0').format(sql.Identifier(self.database)))
        self.created_database = True
        parameters = conninfo_to_dict(url) | {'dbname': self.database}
        self.owner_url = postgres_uri(parameters)
        self.owner = Database(self.owner_url, initialize=True)
        for filename in ('central-control-install.sql', 'content-workbench-install.sql', 'central-content-install.sql'):
            self.owner.conn.execute((ROOT / 'sql' / filename).read_text(), prepare=False)
        password = uuid.uuid4().hex
        self.cluster.execute(sql.SQL('CREATE ROLE {} LOGIN NOINHERIT NOSUPERUSER NOCREATEDB '
            'NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD {}').format(
                sql.Identifier(self.login), sql.Literal(password)))
        self.created_login = True
        self.cluster.execute(sql.SQL('GRANT xcontrol_worker TO {}').format(sql.Identifier(self.login)))
        self.worker_url = postgres_uri(parameters | {'user': self.login, 'password': password})
        self.worker = Database(self.worker_url)
        self.assertEqual(self.worker.one('SELECT current_user AS role,session_user AS login'),
                         {'role': self.login, 'login': self.login})
        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
            self.worker.one('SELECT COUNT(*) FROM xautoposter.news')
        validate_worker_role(self.worker)
        self.assertEqual(self.worker.one('SELECT current_user AS role,session_user AS login'),
                         {'role': 'xcontrol_worker', 'login': self.login})
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config_path, self.report_path = [Path(self.tmp.name) / name for name in ('settings.json', 'result.json')]
        self.cfg = load(ROOT / 'config/settings.json')
        self.source = copy.deepcopy(next(s for s in self.cfg['sources'] if s['id'] == SOURCE_ID))
        self.source['enabled'] = False
        self.cfg['sources'] = [self.source]
        self.cfg['x_tracking']['enabled'] = False
        self.config_path.write_text(json.dumps(self.cfg))
        self.env = {'CONTENT_WORKBENCH_ENABLED': 'true', 'CENTRAL_CONTROL_ENABLED': 'true',
            'CENTRAL_WORKER_DATABASE_URL': self.worker_url, 'DATABASE_URL': 'never-open-the-admin-url'}

    def cleanup_fixture(self):
        for db in (self.worker, self.owner):
            if db is not None:
                db.close()
        if self.created_database:
            self.cluster.execute(self.sql.SQL('DROP DATABASE {} WITH (FORCE)').format(self.sql.Identifier(self.database)))
        if self.created_login:
            self.cluster.execute(self.sql.SQL('DROP ROLE {}').format(self.sql.Identifier(self.login)))
        for role in ROLES:
            if role not in self.initial_roles:
                self.cluster.execute(self.sql.SQL('DROP ROLE IF EXISTS {}').format(self.sql.Identifier(role)))
        self.cluster.close()

    def install(self):
        self.owner.conn.execute(INSTALL.read_text(), prepare=False)

    def run_cli(self, *, transport=None, extra=None, environment=None):
        if self.report_path.exists():
            self.report_path.unlink()
        if extra is None:
            extra = ['--source-id', SOURCE_ID, '--read-public-once']
        # Keep domain/scheme validation; only DNS is excluded from offline tests.
        with patch.dict(os.environ, environment or self.env, clear=True), \
                patch('xautoposter.cli.read_env'), patch('xautoposter.cli.now_utc', return_value=NOW), \
                patch('xautoposter.cli.HTTP', return_value=transport), \
                patch('xautoposter.collectors.validate_url',
                      side_effect=lambda url, domains, **kw: validate_url(url, domains, resolve=False)), \
                patch('xautoposter.cli.OpenAI', side_effect=AssertionError('No models')) as ai, \
                patch('xautoposter.cli.publisher', side_effect=AssertionError('No publisher')) as publisher, \
                patch('builtins.print'):
            code = main(['--config', str(self.config_path), 'content-workbench', 'prepare-chat',
                         '--report', str(self.report_path), *extra])
            ai.assert_not_called()
            publisher.assert_not_called()
        return code, json.loads(self.report_path.read_text()) if self.report_path.exists() else None

    def state(self):
        tables = ('xautoposter.posts', 'xautoposter.api_usage', 'xstudio.studio_drafts',
                  'xstudio.studio_revisions', 'xstudio.studio_operations', 'xcontrol.central_tasks')
        return {**{name: self.owner.one(f'SELECT COUNT(*) AS n FROM {name}')['n'] for name in tables},
                'pause': self.owner.paused(), 'config': self.config_path.read_bytes()}

    def test_normal_cli_requires_migration_then_prepares_once_with_real_worker_login(self):
        transport = PublicRelease(self.source['url'])
        before = self.state()
        with self.assertLogs(level='ERROR') as logs:
            self.assertEqual(self.run_cli(transport=transport), (1, None))
        self.assertTrue(any('source_preparation_permissions_missing' in line for line in logs.output))
        self.assertEqual(transport.calls, [])
        self.assertEqual(self.owner.one('SELECT COUNT(*) n FROM news')['n'], 0)
        self.install()
        self.install()  # Explicit migration is idempotent, without resetting data or ACLs.
        code, report = self.run_cli(transport=transport)
        self.assertEqual(code, 0)
        self.assertEqual((report['status'], report['sources'], report['briefs_created']),
                         ('source_pack_prepared', 1, 1))
        self.assertEqual((report['ai_calls'], report['publications'], report['public_source_reads']), (0, 0, 1))
        self.assertEqual(len(transport.calls), 1)
        news = self.owner.one('SELECT * FROM news')
        self.assertEqual(news['title'], transport.item['tag_name'])
        self.assertEqual(news['url'], transport.item['html_url'])
        self.assertEqual(news['published_at'], transport.item['published_at'])
        self.assertEqual(news['summary'], '官方发布元数据：预发布构建。' + transport.item['body'])
        self.assertEqual((news['used'], news['evaluated_at']), (0, None))
        self.assertEqual(report['expires_at'], iso(NOW + timedelta(hours=17)))
        job = self.owner.one('SELECT * FROM content_jobs')
        brief = self.owner.one('SELECT * FROM xstudio.studio_briefs')
        self.assertEqual(job['status'], 'complete')
        self.assertEqual(json.loads(job['payload_json'])['clusters'], [])
        self.assertEqual(json.loads(job['payload_json'])['ranking'], 'not_requested')
        self.assertEqual(self.state(), before)
        # A second single-source read is still only one GET for that invocation;
        # it cannot change the stored source, job, brief, or original expiration.
        second = PublicRelease(self.source['url'])
        code, repeated = self.run_cli(transport=second)
        self.assertEqual((code, repeated['briefs_existing'], len(second.calls)), (0, 1, 1))
        code, cached = self.run_cli(extra=['--news-id', news['id']])
        self.assertEqual((code, cached['briefs_existing'], cached['public_source_reads']), (0, 1, 0))
        self.assertEqual(self.owner.one('SELECT * FROM news'), news)
        self.assertEqual(self.owner.one('SELECT * FROM content_jobs'), job)
        self.assertEqual(self.owner.one('SELECT * FROM xstudio.studio_briefs'), brief)
        self.assertEqual(self.state(), before)

    def test_only_required_insert_columns_are_granted_and_other_roles_remain_unchanged(self):
        roles = ('xcontrol_reader', 'xcontrol_operator', 'xstudio_reader', 'xstudio_editor', 'xstudio_reviewer')
        def acl():
            return self.owner.rows("SELECT r.rolname,c.relname,c.relacl::text FROM pg_class c CROSS JOIN pg_roles r "
                "WHERE r.rolname=ANY(?) AND c.oid IN ('xautoposter.news'::regclass,'xautoposter.content_jobs'::regclass) "
                'ORDER BY r.rolname,c.relname', (list(roles),))
        before = {(r['rolname'], table, privilege): self.owner.one(
            'SELECT has_any_column_privilege(?,?,?) AS allowed', (r['rolname'], table, privilege))['allowed']
            for r in acl() for table in ('xautoposter.news', 'xautoposter.content_jobs')
            for privilege in ('SELECT', 'INSERT', 'UPDATE')}
        self.install()
        after = {key: self.owner.one('SELECT has_any_column_privilege(?,?,?) AS allowed', key)['allowed']
                 for key in before}
        self.assertEqual(after, before)
        for statement in (
            "INSERT INTO news(id,used) VALUES('synthetic',1)",
            "INSERT INTO news(id,evaluated_at) VALUES('synthetic','2026-11-01')",
            "UPDATE news SET summary='replacement'",
            "DELETE FROM news",
            "INSERT INTO content_jobs(id,failures) VALUES('synthetic',1)",
            "UPDATE content_jobs SET status='discarded'",
            "DELETE FROM content_jobs",
        ):
            with self.subTest(statement=statement), self.assertRaises(self.psycopg.errors.InsufficientPrivilege):
                self.worker.execute(statement)
        self.assertFalse(self.worker.one("SELECT has_table_privilege(current_user,'xautoposter.news','INSERT') AS allowed")['allowed'])
        self.assertFalse(self.worker.one("SELECT has_table_privilege(current_user,'xautoposter.content_jobs','INSERT') AS allowed")['allowed'])

    def test_expired_source_stays_expired_and_lock_contention_does_not_read_public_source(self):
        self.install()
        stale = PublicRelease(self.source['url'], published_at=NOW - timedelta(hours=19))
        code, report = self.run_cli(transport=stale)
        self.assertEqual((code, report['status'], len(stale.calls)), (0, 'no_fresh_sources', 1))
        self.assertEqual(self.owner.one('SELECT COUNT(*) n FROM news')['n'], 0)
        self.assertEqual(self.owner.one('SELECT COUNT(*) n FROM xstudio.studio_briefs')['n'], 0)
        fresh = PublicRelease(self.source['url'])
        with self.owner.lock() as acquired:
            self.assertTrue(acquired)
            code, report = self.run_cli(transport=fresh)
        self.assertEqual((code, report['status'], fresh.calls), (1, 'worker_active', []))

    def test_privileged_connection_is_rejected_before_any_public_read(self):
        self.install()
        transport = PublicRelease(self.source['url'])
        with self.assertLogs(level='ERROR'):
            self.assertEqual(self.run_cli(transport=transport,
                environment=self.env | {'CENTRAL_WORKER_DATABASE_URL': self.owner_url}), (1, None))
        self.assertEqual(transport.calls, [])
        self.assertEqual(self.owner.one('SELECT COUNT(*) n FROM content_jobs')['n'], 0)
