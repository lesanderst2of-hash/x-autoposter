"""Native PostgreSQL role/column/RLS checks through separate restricted LOGINs.

Disposable loopback TEST_DATABASE_URL only. No provider connection or real keys.
The ordinary PostgreSQL CI job discovers this module with the full test suite.
"""
from datetime import UTC, datetime, timedelta
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from urllib.parse import quote, urlencode, urlsplit
import uuid
from xautoposter.central_credentials import (CredentialError, CredentialManager,
    canonical, digest, iso, load_authority, validate_credential_manager_role, verify_authority)
from xautoposter.central_control import Store
from xautoposter.central_runtime import validate_worker_role
from xautoposter.database import Database

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 10, 27, tzinfo=UTC)
ROLES = ('xcontrol_reader', 'xcontrol_operator', 'xcontrol_worker', 'xcontrol_credential_manager')
ACTOR = 'owner@example.com'


def postgres_uri(parameters):
    """Keep Database's explicit PostgreSQL backend detection, including escaped credentials."""
    host, port = parameters.get('host', 'localhost'), str(parameters.get('port', '5432'))
    if host not in ('localhost', '127.0.0.1') or not port.isdigit() or not 1 <= int(port) <= 65535:
        raise ValueError('Only disposable loopback PostgreSQL is supported')
    if parameters.get('hostaddr', '127.0.0.1') != '127.0.0.1':
        raise ValueError('Only disposable loopback PostgreSQL is supported')
    user = quote(str(parameters.get('user', '')), safe='')
    password = quote(str(parameters.get('password', '')), safe='')
    database = quote(str(parameters['dbname']), safe='')
    options = {k: v for k, v in parameters.items() if k not in ('user', 'password', 'host', 'port', 'dbname')}
    query = '?' + urlencode(options, quote_via=quote) if options else ''
    return f'postgresql://{user}:{password}@{host}:{port}/{database}{query}'


@unittest.skipUnless(os.environ.get('TEST_DATABASE_URL') and importlib.util.find_spec('psycopg'),
    'Needs disposable loopback PostgreSQL TEST_DATABASE_URL')
class CentralCredentialsPostgresTests(unittest.TestCase):
    def setUp(self):
        import psycopg
        from psycopg import sql
        from psycopg.conninfo import conninfo_to_dict
        self.psycopg, self.sql = psycopg, sql
        url = os.environ['TEST_DATABASE_URL']
        parsed = urlsplit(url)
        if parsed.scheme not in ('postgres', 'postgresql') or parsed.hostname not in ('127.0.0.1', 'localhost') or 'test' not in parsed.path:
            self.fail('Only a disposable loopback PostgreSQL test cluster is accepted')
        self.cluster = psycopg.connect(url, autocommit=True)
        self.connections, self.logins = [], []
        self.database = 'xcentral_credentials_test_' + uuid.uuid4().hex
        self.created_database = False
        self.initial_roles = {r[0] for r in self.cluster.execute('SELECT rolname FROM pg_roles WHERE rolname=ANY(%s)', (list(ROLES),))}
        self.addCleanup(self.cleanup_fixture)
        self.cluster.execute(sql.SQL('CREATE DATABASE {} TEMPLATE template0').format(sql.Identifier(self.database)))
        self.created_database = True
        params = conninfo_to_dict(url) | {'dbname': self.database}
        self.owner = Database(postgres_uri(params), initialize=True)
        self.connections.append(self.owner)
        self.assertTrue(self.owner.pg, 'Credential fixture must use native PostgreSQL')
        for filename in ('central-control-install.sql', 'central-credentials-install.sql'):
            self.owner.conn.execute((ROOT / 'sql' / filename).read_text(), prepare=False)
        def restricted(role):
            login, password = 'xcredential_' + uuid.uuid4().hex, uuid.uuid4().hex
            self.cluster.execute(sql.SQL('CREATE ROLE {} LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD {}').format(sql.Identifier(login), sql.Literal(password)))
            self.logins.append(login)
            self.cluster.execute(sql.SQL('GRANT {} TO {}').format(sql.Identifier(role), sql.Identifier(login)))
            db = Database(postgres_uri(params | {'user': login, 'password': password}))
            self.connections.append(db)
            self.assertTrue(db.pg, 'Restricted LOGIN fixture must use native PostgreSQL')
            return db, login
        self.operator, self.operator_login = restricted('xcontrol_operator')
        self.operator.execute('SET ROLE xcontrol_operator')
        self.worker, self.worker_login = restricted('xcontrol_worker')
        validate_worker_role(self.worker)
        self.manager, self.manager_login = restricted('xcontrol_credential_manager')
        validate_credential_manager_role(self.manager)
        self.temporary = tempfile.TemporaryDirectory(prefix='.credential-native-', dir=ROOT)
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name)
        self.receipts = self.folder / 'receipts'
        self.receipts.mkdir(mode=0o700)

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

    def request(self, *, provider='gemini', action='revoke', now=NOW, actor=ACTOR):
        op, task = str(uuid.uuid4()), str(uuid.uuid4())
        envelope = None
        if action == 'rotate':
            # Structurally valid ciphertext fixture; the default verifier must not decrypt.
            import base64
            def base(v):
                return base64.urlsafe_b64encode(v).decode().rstrip('=')
            envelope = {'version': 1, 'algorithm': 'RSA-OAEP-256+A256GCM', 'key_id': 'offline-key',
                'context': {'operation_id': op, 'provider': provider, 'action': action, 'actor': actor,
                    'created_at': iso(now), 'expires_at': iso(now + timedelta(minutes=30))},
                'nonce': base(b'0' * 12), 'wrapped_key': base(b'1' * 384), 'ciphertext': base(b'2' * 64)}
        envelope_hash = digest(envelope) if envelope else None
        hashed = digest({'kind': 'credential_change', 'provider': provider, 'action': action,
            'envelope_hash': envelope_hash, 'actor': actor})
        result = {'operation_id': op, 'kind': 'enqueue_task', 'accepted': True, 'task_id': task}
        with self.operator.transaction():
            self.operator.one('SELECT revision FROM xcontrol.central_control WHERE id=1 FOR UPDATE')
            self.operator.execute("INSERT INTO xcontrol.central_tasks(id,kind,status,revision,attempt,created_at,updated_at,payload_json,actor,config_version,max_attempts,available_at) VALUES(?,'credential_change','queued',1,0,?,?,?,?,NULL,1,?)",
                (task, iso(now), iso(now), canonical({'request_id': op}), actor, iso(now)))
            self.operator.execute("INSERT INTO xcontrol.central_operations(id,kind,request_hash,response_json,created_at) VALUES(?,'enqueue_task',?,?,?)",
                (op, hashed, canonical(result), iso(now)))
            self.operator.execute('INSERT INTO xcontrol.central_credential_requests(task_id,operation_id,provider,action,actor,key_id,envelope_json,envelope_hash,created_at) VALUES(?,?,?,?,?,?,?,?,?)',
                (task, op, provider, action, actor, 'offline-key' if envelope else None,
                    canonical(envelope) if envelope else None, envelope_hash, iso(now)))
        return result

    def claim(self):
        return Store(self.worker).claim(now=NOW, kinds=['credential_change'], lease_seconds=300)

    def test_real_sessions_are_separate_and_manager_role_check_rejects_privilege(self):
        self.assertEqual(self.manager.one('SELECT current_user AS role,session_user AS login'),
            {'role': 'xcontrol_credential_manager', 'login': self.manager_login})
        with self.assertRaises(CredentialError):
            validate_credential_manager_role(self.owner)
        with self.assertRaises(CredentialError):
            validate_credential_manager_role(self.worker)
        self.cluster.execute(self.sql.SQL('GRANT xcontrol_reader TO {}').format(self.sql.Identifier(self.manager_login)))
        with self.assertRaises(CredentialError):
            validate_credential_manager_role(self.manager)

    def test_polluted_manager_role_column_write_and_ownership_are_rejected(self):
        self.owner.execute('GRANT UPDATE(desired_paused) ON xcontrol.central_control TO xcontrol_credential_manager')
        with self.assertRaises(CredentialError):
            validate_credential_manager_role(self.manager)
        with self.assertRaises(self.psycopg.errors.RaiseException):
            self.owner.conn.execute((ROOT / 'sql/central-credentials-install.sql').read_text(), prepare=False)
        self.owner.execute('ROLLBACK')
        self.owner.execute('REVOKE UPDATE(desired_paused) ON xcontrol.central_control FROM xcontrol_credential_manager')
        validate_credential_manager_role(self.manager)
        self.owner.execute('CREATE TABLE public.credential_owner_pollution(id integer)')
        self.owner.execute('ALTER TABLE public.credential_owner_pollution OWNER TO xcontrol_credential_manager')
        with self.assertRaises(CredentialError):
            validate_credential_manager_role(self.manager)
        with self.assertRaises(self.psycopg.errors.RaiseException):
            self.owner.conn.execute((ROOT / 'sql/central-credentials-install.sql').read_text(), prepare=False)
        self.owner.execute('ROLLBACK')

    def test_worker_and_operator_cannot_read_ciphertext_but_manager_can(self):
        r = self.request(action='rotate')
        for db in (self.worker, self.operator):
            row = db.one('SELECT task_id,provider,action,envelope_hash FROM xcontrol.central_credential_requests WHERE task_id=?', (r['task_id'],))
            self.assertEqual(row['provider'], 'gemini')
            with self.assertRaises(self.psycopg.errors.InsufficientPrivilege):
                db.one('SELECT envelope_json FROM xcontrol.central_credential_requests WHERE task_id=?', (r['task_id'],))
        row = self.manager.one('SELECT envelope_json FROM xcontrol.central_credential_requests WHERE task_id=?', (r['task_id'],))
        self.assertIn('ciphertext', json.loads(row['envelope_json']))

    def test_ledger_immutable_for_operator_worker_and_manager(self):
        r = self.request()
        for db in (self.operator, self.worker, self.manager):
            for statement in ["UPDATE xcontrol.central_credential_requests SET action='revoke' WHERE task_id=?",
                    'DELETE FROM xcontrol.central_credential_requests WHERE task_id=?']:
                with self.assertRaises(self.psycopg.errors.InsufficientPrivilege):
                    db.execute(statement, (r['task_id'],))
        with self.assertRaises(self.psycopg.errors.InsufficientPrivilege):
            self.manager.execute("UPDATE xcontrol.central_tasks SET status='cancelled' WHERE id=?", (r['task_id'],))

    def test_worker_cannot_forge_owner_cipher_request(self):
        r = self.request()
        with self.assertRaises(self.psycopg.errors.InsufficientPrivilege):
            self.worker.execute("INSERT INTO xcontrol.central_credential_requests(task_id,operation_id,provider,action,actor,created_at) VALUES(?,?,'gemini','revoke',?,?)", (str(uuid.uuid4()), r['operation_id'], ACTOR, iso(NOW)))

    def test_ledger_insert_requires_matching_owner_task_and_operation(self):
        r = self.request()
        # An operator may not bind a new forged request to an existing running task.
        self.claim()
        with self.assertRaises(self.psycopg.errors.InsufficientPrivilege):
            self.operator.execute("INSERT INTO xcontrol.central_credential_requests(task_id,operation_id,provider,action,actor,created_at) VALUES(?,?,'gemini','revoke','other-owner',?)", (r['task_id'], r['operation_id'], iso(NOW)))

    def test_manager_load_authority_real_rls_and_latest_request(self):
        first = self.request()
        self.claim()
        proof = load_authority(self.manager, first['task_id'])
        self.assertTrue(proof['is_latest_request'])
        verify_authority(proof, first['task_id'], NOW)
        self.request(now=NOW + timedelta(milliseconds=1))
        proof = load_authority(self.manager, first['task_id'])
        self.assertFalse(proof['is_latest_request'])
        with self.assertRaises(CredentialError):
            verify_authority(proof, first['task_id'], NOW)

    def test_same_millisecond_requests_fail_closed_instead_of_random_order(self):
        first = self.request()
        self.claim()
        self.request()
        self.assertFalse(load_authority(self.manager, first['task_id'])['is_latest_request'])

    @unittest.skipUnless(os.name == 'posix' and hasattr(os, 'getuid'),
        'Requires POSIX ownership and fcntl credential manager')
    def test_default_pending_real_database_keeps_old_provider_file_without_crypto(self):
        r = self.request(action='rotate')
        self.claim()
        env = self.folder / 'providers.env'
        env.write_text('GEMINI_API_KEY=offline-existing-fixture\n')
        env.chmod(0o600)
        m = CredentialManager(authority_loader=lambda task: load_authority(self.manager, task),
            key_id='offline-key', env_path=env, private_key_path=self.folder / 'does-not-exist.pem',
            receipts=self.receipts, owner_uid=os.getuid(), clock=lambda: NOW)
        result = m.handle(r['task_id'], NOW)
        self.assertEqual(result['status'], 'pending_verification')
        self.assertFalse(result['applied'])
        self.assertEqual(env.read_text(), 'GEMINI_API_KEY=offline-existing-fixture\n')

    def test_manager_missing_table_does_not_trust_task_payload_fallback(self):
        self.request()
        self.owner.execute('DROP TABLE xcontrol.central_credential_requests')
        with self.assertRaises(self.psycopg.errors.UndefinedTable):
            load_authority(self.manager, str(uuid.uuid4()))
