"""Real restricted LOGIN through central business jobs and mocked providers.

Only a disposable loopback TEST_DATABASE_URL is accepted. The fixture creates a
fresh database and a non-inheriting LOGIN with only xcontrol_worker membership;
all business SQL executes through that login after the real runtime role check.
No provider network, production connection, paid call or public post is made.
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
from urllib.parse import quote, urlencode, urlsplit
import uuid

from xautoposter.buffer import Buffer
from xautoposter.central_config import DEFAULT_CONFIG
from xautoposter.central_content import Store as ContentStore
from xautoposter.central_control import CentralControlError, Store
from xautoposter.central_planner import plan
from xautoposter.central_runtime import validate_worker_role
from xautoposter.central_workflow import Workflow
from xautoposter.config import load
from xautoposter.database import Database
from xautoposter.gemini import validate_draft
from xautoposter.pipeline import Pipeline
from xautoposter.tikhub import CollectionBatch
from xautoposter.util import iso, parse_date

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 10, 26, 0, 17, tzinfo=UTC)
ROLES = ('xcontrol_reader', 'xcontrol_operator', 'xcontrol_worker',
         'xstudio_reader', 'xstudio_editor', 'xstudio_reviewer')


def operation():
    return str(uuid.uuid4())


def postgres_uri(parameters):
    """Database requires a URI, not libpq's otherwise valid key=value DSN."""
    host, port = parameters.get('host', 'localhost'), str(parameters.get('port', '5432'))
    if host not in ('localhost', '127.0.0.1') or not port.isdigit() or not 1 <= int(port) <= 65535:
        raise ValueError('Only disposable loopback PostgreSQL is supported')
    if parameters.get('hostaddr', '127.0.0.1') != '127.0.0.1':
        raise ValueError('Only disposable loopback PostgreSQL is supported')
    user = quote(str(parameters.get('user', '')), safe='')
    password = quote(str(parameters.get('password', '')), safe='')
    database = quote(str(parameters['dbname']), safe='')
    options = {key: value for key, value in parameters.items()
               if key not in ('user', 'password', 'host', 'port', 'dbname')}
    query = '?' + urlencode(options, quote_via=quote) if options else ''
    return f'postgresql://{user}:{password}@{host}:{port}/{database}{query}'


class ProviderTransport:
    """Actual Buffer client validates identity, budgeting and delivery receipts."""
    def __init__(self):
        self.remote, self.mutations = [], 0

    @staticmethod
    def channel():
        return {'id': 'fixture-channel', 'organizationId': 'fixture-org', 'service': 'twitter',
                'serviceId': '123456789', 'timezone': 'Asia/Shanghai', 'isQueuePaused': False,
                'isDisconnected': False, 'isLocked': False,
                'metadata': {'__typename': 'TwitterMetadata', 'subscriptionType': 'free'}}

    def page(self):
        return {'edges': [{'node': copy.deepcopy(row)} for row in self.remote],
                'pageInfo': {'hasNextPage': False, 'endCursor': None}}

    def limit(self):
        return {'channelId': 'fixture-channel', 'isAtLimit': False, 'limit': 100,
                'scheduled': len(self.remote), 'sent': 0}

    def json(self, url, **kwargs):
        if url != 'https://api.buffer.com':
            raise AssertionError('Unexpected external provider transport')
        query, variables = kwargs['payload']['query'], kwargs['payload']['variables']
        if 'createPost' in query:
            self.mutations += 1
            values = variables['input']
            row = {'id': 'fixture-remote-' + str(self.mutations), 'text': values['text'],
                   'channelId': values['channelId'], 'status': 'scheduled',
                   'dueAt': values['dueAt'], 'createdAt': iso(NOW), 'sentAt': None,
                   'externalLink': None}
            self.remote.append(row)
            result = {'createPost': {'__typename': 'PostActionSuccess', 'post': copy.deepcopy(row)}}
        elif 'dailyPostingLimits' in query:
            result = ({name: [self.limit()] for name in variables if name.startswith('d')}
                      if 'd0' in variables else {'dailyPostingLimits': [self.limit()]})
        elif 'queue: posts' in query:
            result = {'channel': self.channel(), 'queue': self.page(), 'recent': self.page()}
        elif 'posts(input' in query:
            result = {'posts': self.page()}
        elif 'channel(input' in query:
            result = {'channel': self.channel()}
        else:
            raise AssertionError('Unrecognized mocked Buffer query')
        return {'data': result}, {}


class SourceItem:
    def to_source(self):
        return {'id': 'zhihu:1', 'platform': 'zhihu', 'external_id': '1',
                'url': 'https://www.zhihu.com/question/1', 'title': '公开资料中的变化仍需继续观察',
                'body': '测试资料提到，这项变化需要继续观察，不能据此推断结果。',
                'author': {'id': 'fixture-author', 'name': 'Fixture Author', 'handle': ''},
                'published_at': iso(NOW - timedelta(minutes=10)), 'content_type': 'article',
                'observed_at': iso(NOW), 'metrics': {'likes': 15, 'comments': 3},
                'missing': []}


class FixtureTikHub:
    def __init__(self, transport, key, *, before_call, record_call, **kwargs):
        self.before_call, self.record_call = before_call, record_call

    def collect(self, platform, query, *, mode, **kwargs):
        self.before_call({'platform': platform, 'mode': mode})
        self.record_call({'error_code': None})
        return CollectionBatch(platform=platform, mode=mode, items=[SourceItem()],
                               pages=1, calls=1, stop_reason='no_more_pages')


class FixtureGemini:
    def __init__(self, key, model, *, budget, **kwargs):
        self.budget = budget

    def generate(self, evidence, policy, operation_id):
        self.budget.reserve(operation_id, 'gemini_text', 0.05)
        source_id = evidence['sources'][0]['id']
        draft = validate_draft({'body': '这项变化需要继续观察。', 'hashtags': ['#观察'],
            'claims': [{'statement': '这项变化需要继续观察', 'source_ids': [source_id],
                        'quotes': [{'source_id': source_id, 'text': '这项变化需要继续观察'}]}],
            'uncertainties': [], 'image_prompt': '', 'content_type': 'hotspot_explainer'}, evidence, policy)
        self.budget.settle(operation_id, 0.0002, {'input_tokens': 100, 'output_tokens': 50})
        return {'draft': draft, 'cost_status': 'confirmed', 'cost_usd': 0.0002}

    def audit(self, draft, evidence, operation_id):
        self.budget.reserve(operation_id, 'gemini_audit', 0.05)
        self.budget.settle(operation_id, 0.0002, {'input_tokens': 100, 'output_tokens': 50})
        return {'passed': True, 'cost_status': 'confirmed', 'cost_usd': 0.0002}


@unittest.skipUnless(os.environ.get('TEST_DATABASE_URL') and importlib.util.find_spec('psycopg'),
                     'Needs disposable local PostgreSQL TEST_DATABASE_URL')
class CentralRuntimePostgresTests(unittest.TestCase):
    def setUp(self):
        import psycopg
        from psycopg import sql
        from psycopg.conninfo import conninfo_to_dict
        self.psycopg, self.sql = psycopg, sql
        self.url = os.environ['TEST_DATABASE_URL']
        parsed = urlsplit(self.url)
        if parsed.scheme not in ('postgres', 'postgresql') or parsed.hostname not in ('127.0.0.1', 'localhost') or 'test' not in parsed.path:
            self.fail('Only a disposable loopback PostgreSQL test cluster is accepted')
        self.cluster = psycopg.connect(self.url, autocommit=True)
        self.database = 'xcentral_runtime_test_' + uuid.uuid4().hex
        self.login = 'xcentral_runtime_' + uuid.uuid4().hex
        self.worker, self.owner = None, None
        self.created_database, self.created_login = False, False
        self.initial_roles = {row[0] for row in self.cluster.execute('SELECT rolname FROM pg_roles WHERE rolname=ANY(%s)', (list(ROLES),))}
        self.addCleanup(self.cleanup_fixture)
        self.cluster.execute(sql.SQL('CREATE DATABASE {} TEMPLATE template0').format(sql.Identifier(self.database)))
        self.created_database = True
        parameters = conninfo_to_dict(self.url) | {'dbname': self.database}
        owner_url = postgres_uri(parameters)
        self.owner = Database(owner_url, initialize=True)
        self.assertTrue(self.owner.pg, 'Runtime fixture must use native PostgreSQL')
        for filename in ('central-control-install.sql', 'content-workbench-install.sql', 'central-content-install.sql'):
            self.owner.conn.execute((ROOT / 'sql' / filename).read_text(), prepare=False)
        password = uuid.uuid4().hex
        self.cluster.execute(sql.SQL('CREATE ROLE {} LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE '
            'NOREPLICATION NOBYPASSRLS PASSWORD {}').format(sql.Identifier(self.login), sql.Literal(password)))
        self.created_login = True
        self.cluster.execute(sql.SQL('GRANT xcontrol_worker TO {}').format(sql.Identifier(self.login)))
        self.worker_url = postgres_uri(parameters | {'user': self.login, 'password': password})
        self.worker = Database(self.worker_url)
        self.assertTrue(self.worker.pg, 'Restricted worker LOGIN must use native PostgreSQL')
        # This checks the real session LOGIN before SET ROLE, not a privileged
        # owner connection with a cosmetic worker role selected for a test.
        validate_worker_role(self.worker)
        self.assertEqual(self.worker.one('SELECT current_user AS role,session_user AS login'),
                         {'role': 'xcontrol_worker', 'login': self.login})
        self.owner.conn.execute('SET ROLE xcontrol_operator')
        self.control, self.owner_control = Store(self.worker), Store(self.owner)
        self.content = ContentStore(self.worker)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        folder = Path(self.temporary.name).resolve()
        self.config = copy.deepcopy(DEFAULT_CONFIG)
        self.config['tikhub'].update(enabled=True)
        self.config['tikhub']['platforms']['zhihu'].update(enabled=True, query='变化', cost_micros_per_call=1000)
        self.config['gemini'].update(enabled=True, text_model='fixture-text', audit_model='fixture-audit')
        self.config['budget'].update(daily_micros=1_000_000, monthly_micros=10_000_000, per_call_micros=100_000)
        for model in ('fixture-text', 'fixture-audit'):
            self.config['gemini']['rates'][model] = {'model': model, 'version': 'fixture-v1', 'checked_at': '2026-10-26',
                'input_usd_per_million': 1, 'output_usd_per_million': 2, 'max_call_usd': 0.05}
        self.owner_control.set_config(value=self.config, expected_version=1,
            operation_id=operation(), actor='owner@example.com', now=NOW)
        self.owner_control.set_switch(module='global', paused=False, expected_revision=1,
            operation_id=operation(), actor='owner@example.com', now=NOW)
        self.owner_control.set_publication(paused=False, expected_revision=1,
            operation_id=operation(), actor='owner@example.com', now=NOW)
        self.legacy = load()
        self.legacy['sources'] = []
        self.legacy['x_tracking']['enabled'] = False
        self.legacy['buffer']['batch_snapshot_reads'] = False
        self.legacy['schedule']['lookahead_hours'] = 12
        self.transport = ProviderTransport()
        self.buffer = Buffer('unissued-fixture', 'fixture-org', 'fixture-channel',
                             self.transport, self.worker, self.legacy, clock=lambda: NOW)
        self.pipeline = Pipeline(self.legacy, self.worker, None, None, self.buffer, self.transport, clock=lambda: NOW)
        self.environ = {'GEMINI_API_KEY': 'unissued-fixture', 'TIKHUB_API_KEY': 'unissued-fixture',
                        'BUFFER_X_ACCOUNT_ID': '123456789', 'BUFFER_CHANNEL_ID': 'fixture-channel',
                        'AUTOPOST_ENABLED': 'true', 'CENTRAL_JOBS_ENABLED': 'true'}
        self.workflow = Workflow(self.control, pipeline=self.pipeline, clock=lambda: NOW,
            environ=self.environ, gemini_factory=FixtureGemini, tikhub_factory=FixtureTikHub,
            http_factory=lambda **kwargs: self.transport, config_path=str(folder / 'central.json'))
        self.flags = patch.dict(os.environ, {'CENTRAL_CONTROL_ENABLED': 'true', 'CONTENT_MANUAL_POST_ENABLED': 'false'})
        self.flags.start()
        self.addCleanup(self.flags.stop)
        self.owner_command('apply_config', {'version': 2}, version=None)

    def cleanup_fixture(self):
        for connection in (self.worker, self.owner):
            if connection is not None:
                connection.close()
        if self.created_database:
            self.cluster.execute(self.sql.SQL('DROP DATABASE {} WITH (FORCE)').format(self.sql.Identifier(self.database)))
        if self.created_login:
            self.cluster.execute(self.sql.SQL('DROP ROLE {}').format(self.sql.Identifier(self.login)))
        for role in ROLES:
            if role not in self.initial_roles:
                self.cluster.execute(self.sql.SQL('DROP ROLE IF EXISTS {}').format(self.sql.Identifier(role)))
        self.cluster.close()

    def owner_command(self, kind, payload, *, version=2):
        receipt = self.owner_control.enqueue_task(kind=kind, payload=payload, config_version=version,
            operation_id=operation(), actor='owner@example.com', now=NOW)
        return self.run_task(receipt['task_id'], kind)

    def run_task(self, task_id, kind):
        task = self.control.claim(now=NOW, kinds=[kind], lease_seconds=300)
        self.assertIsNotNone(task)
        self.assertEqual(task['id'], task_id)
        result = self.workflow.execute(task)
        self.control.finish_result(task_id=task['id'], lease_token=task['lease_token'], now=NOW, result=result)
        return result

    def planner_task(self, kind):
        row = self.worker.one('SELECT id FROM xcontrol.central_tasks WHERE kind=? AND status=\'queued\' ORDER BY created_at,id', (kind,))
        self.assertIsNotNone(row, 'Planner did not enqueue ' + kind)
        return self.run_task(row['id'], kind)

    def denied(self, query, params=()):
        with self.assertRaises(self.psycopg.errors.InsufficientPrivilege):
            with self.worker.transaction():
                self.worker.execute(query, params)

    def test_real_login_planner_collection_generation_owner_approval_and_random_buffer_delivery(self):
        self.assertEqual(self.legacy['schedule']['mode'], 'random_daily')
        self.owner_command('set_runtime_pause', {'force': False})
        planned = plan(self.control, clock=lambda: NOW)
        self.assertGreaterEqual(planned['enqueued'], 1)
        self.assertEqual(self.planner_task('collect_tikhub')['input_items'], 1)
        plan(self.control, clock=lambda: NOW)
        self.assertEqual(self.planner_task('build_topics')['topics'], 1)
        plan(self.control, clock=lambda: NOW)
        generated = self.planner_task('generate_text')
        draft_id = generated['draft_id']
        plan(self.control, clock=lambda: NOW)
        self.assertTrue(self.planner_task('audit_text')['passed'])
        self.denied('INSERT INTO xcontrol.central_owner_approvals '
            '(task_id,operation_id,draft_id,revision,actor,account_id,channel_id,created_at) VALUES(?,?,?,?,?,?,?,?)',
            (operation(), operation(), draft_id, 1, 'owner:forged', '123456789', 'fixture-channel', iso(NOW)))
        self.denied('SET ROLE xcontrol_operator')
        result = self.owner_command('approve_draft', {'draft_id': draft_id, 'expected_revision': 1,
            'account_id': '123456789', 'channel_id': 'fixture-channel'})
        self.assertEqual(result['status'], 'ready')
        self.assertEqual(len(self.worker.posts(['ready'])), 1)
        delivery = self.planner_task('publish_inventory')
        self.assertEqual(delivery['submitted'], 1)
        self.assertEqual(self.transport.mutations, 1)
        queued = self.worker.posts(['queued'])
        self.assertEqual(len(queued), 1)
        self.assertIsNotNone(queued[0]['buffer_id'])
        self.assertGreater(parse_date(queued[0]['due_at']), NOW)
        self.assertNotEqual(parse_date(queued[0]['due_at']).minute, 0)
        self.assertGreater(self.worker.api_total('buffer', NOW - timedelta(days=1))['calls'], 0)
        usage = self.worker.one("SELECT id FROM xautoposter.api_usage WHERE provider='buffer' ORDER BY created_at,id LIMIT 1")
        self.worker.charge_api(usage['id'], 0, 0, 0, 'fixture_confirmed')
        self.worker.defer('buffer', NOW, 5)
        self.worker.defer('buffer', NOW, 10)
        self.assertTrue(self.worker.cooldown('buffer', NOW))
        self.worker.event('restricted_login_fixture', 'Synthetic offline permission check', NOW, 'info')
        self.denied('DELETE FROM xautoposter.posts')
        self.denied('CREATE TABLE xautoposter.unexpected_migration(id INTEGER)')
        self.assertEqual(self.worker.one("SELECT COUNT(*) AS n FROM xautoposter.runs WHERE status='complete'")['n'], 1)
        self.assertEqual(self.control.task(self.worker.one("SELECT id FROM xcontrol.central_tasks WHERE kind='approve_draft'")['id'])['status'], 'succeeded')
        for table in ('central_source_revisions', 'central_metric_snapshots', 'central_evidence', 'central_content_audits', 'central_asset_refs'):
            self.denied('UPDATE xcontrol.' + table + ' SET ' + {
                'central_source_revisions': 'created_at=created_at', 'central_metric_snapshots': 'observed_at=observed_at',
                'central_evidence': 'created_at=created_at', 'central_content_audits': 'created_at=created_at',
                'central_asset_refs': 'revision=revision'}[table])
        self.assertEqual(len(self.control.budget_state()), 4)  # settled text/audit and unknown collection, grouped by provider/window/state
        self.assertEqual(self.worker.one("SELECT COUNT(*) AS n FROM xcontrol.central_tasks WHERE actor='system:planner'")['n'], 5)
        self.assertNotIn('unissued-fixture', json.dumps(self.control.state(NOW)))

    def test_reinstall_removes_historical_core_and_studio_grants_without_touching_studio_roles(self):
        self.owner.conn.execute('RESET ROLE')
        first_topic, second_topic = operation(), operation()
        first_post, second_post = operation(), operation()
        first = {'id': first_post, 'topic_id': first_topic, 'topic_label': 'Historical privilege fixture',
            'text': 'Original fixture post', 'text_hash': 'a' * 64, 'evidence_json': '{}',
            'quality_score': 95, 'value_score': 95, 'generated_at': iso(NOW),
            'expires_at': iso(NOW + timedelta(hours=18)), 'status': 'ready', 'run_id': 'fixture',
            'updated_at': iso(NOW), 'news_ids': []}
        self.assertTrue(self.owner.add_post(first, NOW))
        self.owner.execute('INSERT INTO xautoposter.topics(id,label,created_at) VALUES(?,?,?)',
                           (second_topic, 'Operator insert privilege fixture', iso(NOW)))
        self.owner.execute('GRANT UPDATE(text) ON xautoposter.posts TO xcontrol_worker')
        self.owner.execute('GRANT INSERT ON xautoposter.posts TO xcontrol_operator')
        self.owner.execute('GRANT UPDATE(body) ON xstudio.studio_revisions TO xcontrol_worker')
        # This role is outside the central role set. Reinstall must preserve its
        # existing ACL rather than broadly revoking unrelated application roles.
        self.owner.execute('GRANT UPDATE(text) ON xautoposter.posts TO xstudio_editor')
        self.assertEqual(self.worker.execute('UPDATE xautoposter.posts SET text=? WHERE id=?',
            ('Historical unrestricted edit', first_post)).rowcount, 1)
        self.worker.execute('UPDATE xstudio.studio_revisions SET body=body')
        insert = ('INSERT INTO xautoposter.posts(id,topic_id,text,text_hash,evidence_json,'
            'quality_score,value_score,generated_at,expires_at,status,run_id,updated_at) '
            'VALUES(?,?,?,?,?,?,?,?,?,?,?,?)')
        values = (second_post, second_topic, 'Historical operator insert', 'b' * 64, '{}',
                  95, 95, iso(NOW), iso(NOW + timedelta(hours=18)), 'ready', 'fixture', iso(NOW))
        self.owner.conn.execute('SET ROLE xcontrol_operator')
        self.assertEqual(self.owner.execute(insert, values).rowcount, 1)
        self.owner.conn.execute('RESET ROLE')
        self.owner.conn.execute((ROOT / 'sql/central-content-install.sql').read_text(), prepare=False)
        # An actual SQL operation must now fail with insufficient privilege;
        # uniqueness or a business validation failure would not prove the ACL.
        self.denied('UPDATE xautoposter.posts SET text=? WHERE id=?', ('Forbidden edit', first_post))
        self.denied('UPDATE xstudio.studio_revisions SET body=body')
        self.assertEqual(self.worker.one('SELECT text FROM xautoposter.posts WHERE id=?',
            (first_post,))['text'], 'Historical unrestricted edit')
        self.owner.conn.execute('SET ROLE xcontrol_operator')
        with self.assertRaises(self.psycopg.errors.InsufficientPrivilege):
            with self.owner.transaction():
                self.owner.execute(insert, values)
        self.owner.conn.execute('RESET ROLE')
        kept = self.owner.one("SELECT has_column_privilege('xstudio_editor','xautoposter.posts','text','UPDATE') AS kept")
        self.assertTrue(kept['kept'])
        # The required executor grants remain usable after cleanup.
        self.worker.execute('UPDATE xautoposter.posts SET error=NULL WHERE id=?', (first_post,))
        self.worker.event('post_acl_reinstall', 'Synthetic reinstall permission readback', NOW, 'info')

    def test_runtime_refuses_privileged_or_operator_member_login_before_set_role(self):
        self.worker.conn.execute('RESET ROLE')
        self.cluster.execute(self.sql.SQL('ALTER ROLE {} CREATEDB').format(self.sql.Identifier(self.login)))
        try:
            with self.assertRaisesRegex(CentralControlError, '^central_configuration_invalid$'):
                validate_worker_role(self.worker)
        finally:
            self.cluster.execute(self.sql.SQL('ALTER ROLE {} NOCREATEDB').format(self.sql.Identifier(self.login)))
        self.cluster.execute(self.sql.SQL('GRANT xcontrol_operator TO {}').format(self.sql.Identifier(self.login)))
        try:
            with self.assertRaisesRegex(CentralControlError, '^central_configuration_invalid$'):
                validate_worker_role(self.worker)
        finally:
            self.cluster.execute(self.sql.SQL('REVOKE xcontrol_operator FROM {}').format(self.sql.Identifier(self.login)))
        validate_worker_role(self.worker)
        self.assertEqual(self.worker.one('SELECT current_user AS role')['role'], 'xcontrol_worker')
        # Selecting a low-privilege role on a superuser session must not turn
        # that privileged LOGIN into an acceptable production worker identity.
        self.owner.conn.execute('RESET ROLE')
        self.owner.conn.execute('SET ROLE xcontrol_worker')
        with self.assertRaisesRegex(CentralControlError, '^central_configuration_invalid$'):
            validate_worker_role(self.owner)
