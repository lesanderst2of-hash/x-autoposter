"""Native read-only manager LOGIN and immutable owner-proof permissions.

Only a fresh database in a disposable loopback PostgreSQL test cluster is used.
The real operator writer, worker lease and independent manager DB reader execute
their SQL as separate restricted LOGINs. Only systemctl transport is simulated;
there is no service operation, provider request, production DDL or deployment.
"""

from datetime import UTC, datetime, timedelta
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from urllib.parse import quote, urlencode, urlsplit
import uuid

from xautoposter.central_control import Store
from xautoposter.central_maintenance import (
    MaintenanceError, MaintenanceManager, authority_reader, validate_manager_role,
)
from xautoposter.central_release import ReleaseError, load_authority, verify_authority
from xautoposter.central_runtime import validate_worker_role
from xautoposter.database import Database
from xautoposter.util import iso

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 10, 27, 4, tzinfo=UTC)
ACTOR = 'owner@example.com'
ROLES = ('xcontrol_reader', 'xcontrol_operator', 'xcontrol_worker', 'xcontrol_manager')


def identifier():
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


@unittest.skipUnless(importlib.util.find_spec('psycopg'), 'Needs the existing PostgreSQL driver')
class PostgresUriTests(unittest.TestCase):
    def test_native_fixture_uri_preserves_escaped_credentials_database_and_options(self):
        from psycopg.conninfo import conninfo_to_dict
        from test_central_runtime_postgres import postgres_uri as runtime_uri
        parameters = {'host': 'localhost', 'port': '5432', 'user': 'fixture:role',
            'password': 'fixture+:/@?#%=', 'dbname': 'test fixture', 'sslmode': 'prefer',
            'options': '-c statement_timeout=25000'}
        for build in (postgres_uri, runtime_uri):
            with self.subTest(builder=build.__module__):
                value = build(parameters)
                self.assertTrue(value.startswith('postgresql://'))
                self.assertNotIn(parameters['password'], value)
                self.assertEqual(conninfo_to_dict(value), parameters)
                with self.assertRaises(ValueError):
                    build(parameters | {'hostaddr': '203.0.113.1'})


@unittest.skipUnless(os.environ.get('TEST_DATABASE_URL') and importlib.util.find_spec('psycopg'),
                     'Needs disposable loopback PostgreSQL TEST_DATABASE_URL')
class CentralManagerPostgresTests(unittest.TestCase):
    def setUp(self):
        import psycopg
        from psycopg import sql
        from psycopg.conninfo import conninfo_to_dict
        self.psycopg, self.sql = psycopg, sql
        url = os.environ['TEST_DATABASE_URL']
        parsed = urlsplit(url)
        if (parsed.scheme not in ('postgres', 'postgresql')
                or parsed.hostname not in ('127.0.0.1', 'localhost') or 'test' not in parsed.path):
            self.fail('Only a disposable loopback PostgreSQL test cluster is accepted')
        self.cluster = psycopg.connect(url, autocommit=True)
        self.database = 'xcentral_manager_test_' + uuid.uuid4().hex
        self.connections, self.logins = [], []
        self.created_database = False
        self.initial_roles = {row[0] for row in self.cluster.execute(
            'SELECT rolname FROM pg_roles WHERE rolname=ANY(%s)', (list(ROLES),))}
        self.addCleanup(self.cleanup_fixture)
        self.cluster.execute(sql.SQL('CREATE DATABASE {} TEMPLATE template0').format(sql.Identifier(self.database)))
        self.created_database = True
        self.params = conninfo_to_dict(url) | {'dbname': self.database}
        self.admin = Database(postgres_uri(self.params), initialize=True)
        self.connections.append(self.admin)
        self.assertTrue(self.admin.pg, 'Manager fixture must use native PostgreSQL')
        self.install = (ROOT / 'sql/central-manager-install.sql').read_text()
        self.admin.conn.execute((ROOT / 'sql/central-control-install.sql').read_text(), prepare=False)
        self.admin.conn.execute(self.install, prepare=False)
        self.operator, self.operator_login, _ = self.restricted('xcontrol_operator')
        self.operator.execute('SET ROLE xcontrol_operator')
        self.worker, self.worker_login, _ = self.restricted('xcontrol_worker')
        validate_worker_role(self.worker)
        self.manager, self.manager_login, self.manager_url = self.restricted('xcontrol_manager')
        validate_manager_role(self.manager)
        self.reader, self.reader_login, _ = self.restricted('xcontrol_reader')
        self.reader.execute('SET ROLE xcontrol_reader')
        self.control, self.worker_control = Store(self.operator), Store(self.worker)
        self.temp = tempfile.TemporaryDirectory(prefix='.manager-native-')
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name).resolve()
        self.calls = []

    def restricted(self, role):
        login, password = 'xmanager_' + uuid.uuid4().hex, uuid.uuid4().hex
        self.cluster.execute(self.sql.SQL('CREATE ROLE {} LOGIN NOINHERIT NOSUPERUSER NOCREATEDB '
            'NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD {}').format(
                self.sql.Identifier(login), self.sql.Literal(password)))
        self.logins.append(login)
        self.cluster.execute(self.sql.SQL('GRANT {} TO {}').format(self.sql.Identifier(role), self.sql.Identifier(login)))
        url = postgres_uri(self.params | {'user': login, 'password': password})
        db = Database(url)
        self.connections.append(db)
        self.assertTrue(db.pg, 'Restricted LOGIN fixture must use native PostgreSQL')
        return db, login, url

    def cleanup_fixture(self):
        for db in reversed(self.connections):
            db.close()
        if self.created_database:
            self.cluster.execute(self.sql.SQL('DROP DATABASE {} WITH (FORCE)').format(self.sql.Identifier(self.database)))
        for login in self.logins:
            self.cluster.execute(self.sql.SQL('DROP ROLE {}').format(self.sql.Identifier(login)))
        for role in ROLES:
            if role not in self.initial_roles:
                self.cluster.execute(self.sql.SQL('DROP ROLE IF EXISTS {}').format(self.sql.Identifier(role)))
        self.cluster.close()

    def command(self, *, action='stop'):
        payload = {'module': 'publisher', 'action': action}
        receipt = self.control.enqueue_task(kind='service_action', payload=payload,
            operation_id=identifier(), actor=ACTOR, max_attempts=1, config_version=None, now=NOW)
        task = self.worker_control.claim(now=NOW, kinds=('service_action',), lease_seconds=300)
        self.assertEqual(task['id'], receipt['task_id'])
        return receipt, task, payload

    def denied(self, db, query, params=()):
        with self.assertRaises(self.psycopg.errors.InsufficientPrivilege):
            with db.transaction():
                db.execute(query, params)

    def broker(self):
        def runner(command, **kwargs):
            self.calls.append((command, kwargs))
            return subprocess.CompletedProcess(command, 0,
                stdout=b'ActiveState=inactive\nSubState=dead\nUnitFileState=disabled\n', stderr=b'')
        return MaintenanceManager(state=self.folder, backups=self.folder / 'private/backups',
            runner=runner, sources={}, authority_loader=authority_reader(self.manager_url), clock=lambda: NOW)

    def test_real_operator_worker_and_independent_manager_login_complete_owner_proof(self):
        receipt, task, payload = self.command()
        self.assertEqual(self.manager.one('SELECT current_user AS role,session_user AS login'),
                         {'role': 'xcontrol_manager', 'login': self.manager_login})
        self.assertEqual(self.worker.one('SELECT current_user AS role,session_user AS login'),
                         {'role': 'xcontrol_worker', 'login': self.worker_login})
        raw = load_authority(self.manager, task['id'])
        proof = verify_authority(raw, task['id'], payload, NOW, kinds=('service_action',))
        self.assertEqual(proof['operation_id'], receipt['operation_id'])
        self.assertEqual(proof['actor'], ACTOR)
        self.assertEqual(raw['operation_request_hash'], self.operator.one(
            'SELECT request_hash FROM xcontrol.central_operations WHERE id=?', (receipt['operation_id'],))['request_hash'])
        broker = self.broker()
        result = broker.handle({'id': task['id'], 'kind': 'service_action', 'payload': payload, 'at': iso(NOW)}, NOW)
        self.assertEqual(result['status'], 'succeeded')
        self.assertTrue(result['result']['applied'])
        self.assertEqual(self.calls[0][0], ['systemctl', 'stop', 'x-central-publisher.service'])
        self.assertEqual(len(self.calls), 2)
        self.assertTrue(all('shell' not in kwargs for _, kwargs in self.calls))

    def test_worker_cannot_forge_maintenance_task_operation_audit_or_rewrite_intent(self):
        receipt, task, payload = self.command()
        forged = identifier()
        self.denied(self.worker, 'INSERT INTO xcontrol.central_tasks '
            '(id,kind,status,revision,attempt,created_at,updated_at,payload_json,actor,max_attempts,available_at) '
            "VALUES(?,'service_action','queued',1,0,?,?,?,?,1,?)",
            (forged, iso(NOW), iso(NOW), json.dumps(payload), ACTOR, iso(NOW)))
        for column, value in (('kind', 'service_action'), ('actor', ACTOR), ('payload_json', '{}'),
                              ('config_version', None), ('max_attempts', 1)):
            self.denied(self.worker, f'UPDATE xcontrol.central_tasks SET {column}=? WHERE id=?', (value, task['id']))
        self.denied(self.worker, 'INSERT INTO xcontrol.central_operations(id,kind,request_hash,response_json,created_at) '
            "VALUES(?,'enqueue_task',?,?,?)", (forged, '0' * 64,
                json.dumps({'task_id': task['id'], 'kind': 'enqueue_task', 'accepted': True}), iso(NOW)))
        for audit_kind in ('service_action', 'enqueue_task'):
            self.denied(self.worker, 'INSERT INTO xcontrol.central_audit(operation_id,actor,kind,target_id,created_at) '
                'VALUES(?,?,?,?,?)', (identifier(), ACTOR, audit_kind, task['id'], iso(NOW)))
        self.denied(self.worker, 'SET ROLE xcontrol_manager')
        raw = load_authority(self.manager, task['id'])
        self.assertEqual(verify_authority(raw, task['id'], payload, NOW)['operation_id'], receipt['operation_id'])

    def test_immutable_operation_and_audit_cannot_be_modified_by_any_application_role(self):
        receipt, task, payload = self.command()
        for db in (self.operator, self.worker, self.manager, self.reader):
            for query in (
                "UPDATE xcontrol.central_operations SET request_hash='" + 'f' * 64 + "' WHERE id=?",
                'DELETE FROM xcontrol.central_operations WHERE id=?',
                "UPDATE xcontrol.central_audit SET actor='owner:forged' WHERE operation_id=?",
                'DELETE FROM xcontrol.central_audit WHERE operation_id=?',
            ):
                self.denied(db, query, (receipt['operation_id'],))
        self.assertEqual(verify_authority(load_authority(self.manager, task['id']), task['id'], payload, NOW)['actor'], ACTOR)

    def test_manager_is_read_only_business_tasks_hidden_and_other_roles_cannot_read_private_lease(self):
        _, task, _ = self.command()
        business = self.control.enqueue_task(kind='build_topics', payload={}, operation_id=identifier(),
                                            actor=ACTOR, now=NOW)
        self.assertIsNone(self.manager.one('SELECT id FROM xcontrol.central_tasks WHERE id=?', (business['task_id'],)))
        self.assertIsNone(load_authority(self.manager, business['task_id']))
        self.assertIsNotNone(self.manager.one('SELECT lease_expires_at FROM xcontrol.central_tasks WHERE id=?', (task['id'],)))
        for db in (self.manager, self.reader, self.operator):
            self.denied(db, 'SELECT lease_token FROM xcontrol.central_tasks')
        for db in (self.reader, self.operator):
            self.denied(db, 'SELECT lease_expires_at FROM xcontrol.central_tasks')
        for query, params in (
            ("UPDATE xcontrol.central_tasks SET status='cancelled' WHERE id=?", (task['id'],)),
            ('DELETE FROM xcontrol.central_tasks WHERE id=?', (task['id'],)),
            ("INSERT INTO xcontrol.central_audit(operation_id,actor,kind,target_id,created_at) VALUES(?,'owner:fake','service_action',NULL,'now')", (identifier(),)),
            ('UPDATE xcontrol.central_control SET desired_paused=0 WHERE id=1', ()),
        ):
            self.denied(self.manager, query, params)
        self.denied(self.reader, 'UPDATE xcontrol.central_control SET desired_paused=0 WHERE id=1')
        self.denied(self.manager, 'SELECT text FROM xautoposter.posts')
        self.denied(self.manager, 'CREATE TABLE xcontrol.manager_not_read_only(id INTEGER)')

    def test_cancelled_expired_wrong_payload_or_missing_owner_proof_never_runs_service(self):
        receipt, task, payload = self.command()
        broker = self.broker()
        for request in ({'id': identifier(), 'kind': 'service_action', 'payload': payload},
                        {'id': task['id'], 'kind': 'service_action', 'payload': payload | {'action': 'start'}}):
            with self.assertRaises(MaintenanceError):
                broker.handle(request, NOW)
        self.assertEqual(self.calls, [])
        self.control.request_cancel(task_id=task['id'], expected_revision=task['revision'],
            operation_id=identifier(), actor=ACTOR, now=NOW)
        with self.assertRaisesRegex(ReleaseError, '^lease_lost$'):
            verify_authority(load_authority(self.manager, task['id']), task['id'], payload, NOW)
        with self.assertRaises(MaintenanceError):
            broker.handle({'id': task['id'], 'kind': 'service_action', 'payload': payload}, NOW)
        self.assertEqual(self.calls, [])
        # A fresh independent owner task can still run after the refused request.
        _, next_task, next_payload = self.command(action='status')
        with self.assertRaisesRegex(ReleaseError, '^lease_lost$'):
            verify_authority(load_authority(self.manager, next_task['id']), next_task['id'], next_payload,
                             NOW + timedelta(seconds=301))
        self.assertEqual(list(broker.receipts.glob('*.json')), [])
        # A root-only corruption fixture proves no fallback to task.actor alone.
        self.admin.execute('DELETE FROM xcontrol.central_audit WHERE operation_id=?', (receipt['operation_id'],))
        self.assertIsNone(load_authority(self.manager, task['id']))

    def test_validate_manager_role_rejects_superuser_cosmetic_role_and_extra_membership(self):
        self.admin.execute('SET ROLE xcontrol_manager')
        try:
            with self.assertRaises(MaintenanceError):
                validate_manager_role(self.admin)
        finally:
            self.admin.execute('RESET ROLE')
        with self.assertRaises(MaintenanceError):
            validate_manager_role(self.worker)
        for unsafe, restore in (('CREATEDB', 'NOCREATEDB'), ('INHERIT', 'NOINHERIT')):
            self.cluster.execute(self.sql.SQL('ALTER ROLE {} ' + unsafe).format(self.sql.Identifier(self.manager_login)))
            try:
                with self.assertRaises(MaintenanceError):
                    validate_manager_role(self.manager)
            finally:
                self.cluster.execute(self.sql.SQL('ALTER ROLE {} ' + restore).format(self.sql.Identifier(self.manager_login)))
        self.cluster.execute(self.sql.SQL('GRANT xcontrol_reader TO {}').format(self.sql.Identifier(self.manager_login)))
        try:
            with self.assertRaises(MaintenanceError):
                validate_manager_role(self.manager)
        finally:
            self.cluster.execute(self.sql.SQL('REVOKE xcontrol_reader FROM {}').format(self.sql.Identifier(self.manager_login)))
        validate_manager_role(self.manager)

    def test_reinstall_removes_historical_manager_table_column_and_schema_privileges(self):
        _, task, payload = self.command()
        topic, post = identifier(), identifier()
        self.admin.execute('INSERT INTO xautoposter.topics(id,label,created_at) VALUES(?,?,?)', (topic, 'fixture', iso(NOW)))
        self.admin.execute('INSERT INTO xautoposter.posts(id,topic_id,text,text_hash,evidence_json,quality_score,value_score,'
            'generated_at,expires_at,status,run_id,updated_at) VALUES(?,?,?,?,?,90,90,?,?,?,?,?)',
            (post, topic, 'original fixture', identifier(), '{}', iso(NOW), iso(NOW + timedelta(days=1)),
             'ready', identifier(), iso(NOW)))
        self.admin.execute('GRANT USAGE ON SCHEMA xautoposter TO xcontrol_manager')
        self.admin.execute('GRANT SELECT(id,text),UPDATE(text) ON xautoposter.posts TO xcontrol_manager')
        self.admin.execute('GRANT UPDATE(desired_paused) ON xcontrol.central_control TO xcontrol_manager')
        self.admin.execute('GRANT CREATE ON SCHEMA xcontrol TO xcontrol_manager')
        self.manager.execute('UPDATE xautoposter.posts SET text=? WHERE id=?', ('historical broad access', post))
        self.assertEqual(self.admin.one('SELECT text FROM xautoposter.posts WHERE id=?', (post,))['text'], 'historical broad access')
        self.admin.conn.execute(self.install, prepare=False)
        self.denied(self.manager, 'UPDATE xautoposter.posts SET text=? WHERE id=?', ('forbidden after reinstall', post))
        self.denied(self.manager, 'UPDATE xcontrol.central_control SET desired_paused=0 WHERE id=1')
        self.denied(self.manager, 'CREATE TABLE xcontrol.forbidden_after_reinstall(id INTEGER)')
        self.assertFalse(self.admin.one("SELECT has_column_privilege('xcontrol_manager','xautoposter.posts','text','UPDATE') AS allowed")['allowed'])
        self.assertEqual(verify_authority(load_authority(self.manager, task['id']), task['id'], payload, NOW)['actor'], ACTOR)

    def test_installer_rejects_existing_owner_capability_and_preserves_other_role_grants(self):
        self.admin.execute('CREATE TABLE public.unrelated_legacy(id INTEGER)')
        self.admin.execute('GRANT SELECT ON public.unrelated_legacy TO xcontrol_reader')
        self.admin.conn.execute(self.install, prepare=False)
        self.assertTrue(self.admin.one("SELECT has_table_privilege('xcontrol_reader','public.unrelated_legacy','SELECT') AS allowed")['allowed'])
        self.admin.execute('CREATE TABLE public.manager_owned_before_review(id INTEGER)')
        self.admin.execute('ALTER TABLE public.manager_owned_before_review OWNER TO xcontrol_manager')
        try:
            with self.assertRaises(self.psycopg.errors.RaiseException):
                self.admin.conn.execute(self.install, prepare=False)
            self.admin.execute('ROLLBACK')
        finally:
            self.admin.execute('DROP TABLE public.manager_owned_before_review')


if __name__ == '__main__':
    unittest.main()
