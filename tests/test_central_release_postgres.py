"""Native release-observer ACL/RLS tests in disposable loopback databases only.

The optional TEST_DATABASE_URL must name a local test cluster administered by a
test superuser. Every test creates its own empty database and generated LOGINs.
No production credential, host probe, provider call or deployment is involved.
"""

import importlib.util
import os
from pathlib import Path
import unittest
from urllib.parse import quote, urlencode, urlsplit
import uuid

from xautoposter.central_release import ReleaseError
from xautoposter.database import Database

ROOT = Path(__file__).resolve().parents[1]
ROLES = ('xcontrol_reader', 'xcontrol_operator', 'xcontrol_worker', 'xcontrol_release_observer')


def postgres_uri(parameters):
    host, port = parameters.get('host', 'localhost'), str(parameters.get('port', '5432'))
    if (host not in ('localhost', '127.0.0.1') or not port.isdigit()
            or not 1 <= int(port) <= 65535 or parameters.get('hostaddr', '127.0.0.1') != '127.0.0.1'
            or parameters.get('service') or parameters.get('servicefile') or parameters.get('replication')):
        raise ValueError('Only disposable loopback PostgreSQL is supported')
    user = quote(str(parameters.get('user', '')), safe='')
    password = quote(str(parameters.get('password', '')), safe='')
    database = quote(str(parameters['dbname']), safe='')
    options = {key: value for key, value in parameters.items()
               if key not in ('user', 'password', 'host', 'port', 'dbname')}
    query = '?' + urlencode(options, quote_via=quote) if options else ''
    return f'postgresql://{user}:{password}@{host}:{port}/{database}{query}'


@unittest.skipUnless(importlib.util.find_spec('psycopg'), 'Needs the existing PostgreSQL driver')
class ReleaseFixtureUriTests(unittest.TestCase):
    def test_fixture_uri_preserves_escaping_and_refuses_remote_overrides(self):
        from psycopg.conninfo import conninfo_to_dict
        parameters = {'host': '127.0.0.1', 'port': '5432', 'user': 'fixture:role',
            'password': 'fixture+:/@?#%=', 'dbname': 'test fixture', 'sslmode': 'prefer'}
        self.assertEqual(conninfo_to_dict(postgres_uri(parameters)), parameters)
        for patch in ({'host': 'db.example'}, {'hostaddr': '203.0.113.1'}, {'port': '654321'},
                      {'service': 'external'}, {'servicefile': '/tmp/external'}, {'replication': 'true'}):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                postgres_uri(parameters | patch)


@unittest.skipUnless(os.environ.get('TEST_DATABASE_URL') and importlib.util.find_spec('psycopg'),
                     'Needs disposable loopback PostgreSQL TEST_DATABASE_URL')
class CentralReleasePostgresTests(unittest.TestCase):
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
        parameters = conninfo_to_dict(url)
        # In particular, hostaddr/service must not override a loopback URI.
        postgres_uri(parameters)
        self.cluster = psycopg.connect(url, autocommit=True)
        if not self.cluster.execute('SELECT rolsuper FROM pg_roles WHERE rolname=current_user').fetchone()[0]:
            self.cluster.close()
            self.skipTest('Needs the disposable test cluster administrator')
        self.database = 'xcentral_release_test_' + uuid.uuid4().hex
        self.connections, self.logins = [], []
        self.created_database = False
        self.initial_roles = {row[0] for row in self.cluster.execute(
            'SELECT rolname FROM pg_roles WHERE rolname=ANY(%s)', (list(ROLES),))}
        self.addCleanup(self.cleanup_fixture)
        self.cluster.execute(sql.SQL('CREATE DATABASE {} TEMPLATE template0').format(sql.Identifier(self.database)))
        self.created_database = True
        self.params = parameters | {'dbname': self.database}
        self.admin = Database(postgres_uri(self.params), initialize=True)
        self.connections.append(self.admin)
        self.assertTrue(self.admin.pg, 'The observer fixture must use native PostgreSQL')
        self.admin.conn.execute((ROOT / 'sql/central-control-install.sql').read_text(), prepare=False)
        self.install = (ROOT / 'sql/central-release-install.sql').read_text()
        if not self._testMethodName.startswith('test_non_super_installer_'):
            self.reinstall()
            self.observer, self.observer_login = self.restricted('xcontrol_release_observer')

    def reinstall(self):
        self.admin.conn.execute(self.install, prepare=False)

    def restricted(self, role=None):
        login, password = 'xrelease_' + uuid.uuid4().hex, uuid.uuid4().hex
        self.cluster.execute(self.sql.SQL('CREATE ROLE {} LOGIN NOINHERIT NOSUPERUSER NOCREATEDB '
            'NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD {}').format(
                self.sql.Identifier(login), self.sql.Literal(password)))
        self.logins.append(login)
        if role:
            self.cluster.execute(self.sql.SQL('GRANT {} TO {}').format(
                self.sql.Identifier(role), self.sql.Identifier(login)))
        db = Database(postgres_uri(self.params | {'user': login, 'password': password}))
        self.connections.append(db)
        return db, login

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

    @staticmethod
    def validate(db):
        # Delayed import keeps test collection possible while the independent
        # runtime wiring is being developed; this is the real production check.
        from xautoposter.central_release_runtime import validate_release_role
        validate_release_role(db)

    def denied(self, db, query, params=()):
        # Read-only defaults are defense in depth, not a substitute for ACLs.
        db.execute('SET default_transaction_read_only=off')
        with self.assertRaises(self.psycopg.errors.InsufficientPrivilege):
            with db.transaction():
                db.execute(query, params)

    def reject_identity(self, db):
        with self.assertRaisesRegex(ReleaseError, '^observation_unavailable$'):
            self.validate(db)

    def alter_login(self, clause):
        self.cluster.execute(self.sql.SQL('ALTER ROLE {} ').format(self.sql.Identifier(self.observer_login))
                             + self.sql.SQL(clause))

    def seed_posts(self):
        for status in ('sending', 'uncertain', 'published'):
            post_id = str(uuid.uuid4())
            self.admin.execute('INSERT INTO xautoposter.topics(id,label,created_at) VALUES(?,?,?)',
                               (post_id, 'fixture', '2026-10-27T00:00:00+00:00'))
            self.admin.execute('INSERT INTO xautoposter.posts('
                'id,topic_id,text,text_hash,evidence_json,quality_score,value_score,generated_at,expires_at,'
                'status,run_id,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                (post_id, post_id, 'private fixture ' + status, uuid.uuid4().hex, '{}', 90, 90,
                 '2026-10-27T00:00:00+00:00', '2026-10-28T00:00:00+00:00', status,
                 str(uuid.uuid4()), '2026-10-27T00:00:00+00:00'))

    def test_real_narrow_login_reads_exact_observation_and_count_columns(self):
        self.seed_posts()
        self.admin.execute("INSERT INTO xcontrol.central_switches(module,revision,desired_paused,updated_at) "
                           "VALUES('tikhub',1,1,'2026-10-27')")
        self.validate(self.observer)
        self.assertEqual(self.observer.one('SELECT current_user AS role,session_user AS login'),
                         {'role': 'xcontrol_release_observer', 'login': self.observer_login})
        self.assertEqual(self.observer.one('SHOW default_transaction_read_only'),
                         {'default_transaction_read_only': 'on'})
        self.assertEqual(self.observer.one('SELECT id,revision,desired_paused,event_seq '
            'FROM xcontrol.central_control WHERE id=1')['desired_paused'], 1)
        self.assertEqual(self.observer.rows('SELECT module,revision,desired_paused '
            'FROM xcontrol.central_switches'), [{'module': 'global', 'revision': 1, 'desired_paused': 1}])
        self.assertEqual(self.observer.one('SELECT desired_version,applied_version,applied_json '
            'FROM xcontrol.central_config'), {'desired_version': 1, 'applied_version': 0, 'applied_json': None})
        self.assertEqual(self.observer.one("SELECT COUNT(*) AS n FROM xautoposter.posts "
            "WHERE status IN ('sending','uncertain')"), {'n': 2})
        self.assertEqual(self.observer.one('SELECT paused FROM xautoposter.control WHERE id=1'), {'paused': 1})

    def test_initial_lineage_is_unknown_and_reinstallation_preserves_handoff(self):
        first = self.admin.one('SELECT * FROM xcontrol.central_release_lineage')
        self.assertEqual(str(uuid.UUID(first['history_id'])), first['history_id'])
        self.assertEqual((first['id'], first['ownership_epoch'], first['publication_owner']), (1, 1, 'unknown'))
        self.reinstall()
        self.assertEqual(self.admin.one('SELECT * FROM xcontrol.central_release_lineage'), first)
        self.admin.execute("UPDATE xcontrol.central_release_lineage SET ownership_epoch=7,publication_owner='legacy'")
        self.reinstall()
        self.assertEqual(self.admin.one('SELECT * FROM xcontrol.central_release_lineage'),
                         first | {'ownership_epoch': 7, 'publication_owner': 'legacy'})
        self.validate(self.observer)
        self.assertEqual(self.observer.one('SELECT history_id,ownership_epoch,publication_owner '
            'FROM xcontrol.central_release_lineage WHERE id=1')['publication_owner'], 'legacy')

    def test_lineage_constraints_reject_non_singleton_non_uuid_epoch_and_owner(self):
        for query in ("UPDATE xcontrol.central_release_lineage SET id=2",
                      "UPDATE xcontrol.central_release_lineage SET history_id='not-a-uuid'",
                      'UPDATE xcontrol.central_release_lineage SET ownership_epoch=0',
                      "UPDATE xcontrol.central_release_lineage SET publication_owner='ready'"):
            with self.subTest(query=query), self.assertRaises(self.psycopg.errors.CheckViolation):
                with self.admin.transaction():
                    self.admin.execute(query)

    def test_columns_private_content_and_all_writes_remain_denied(self):
        self.validate(self.observer)
        for query in ('SELECT * FROM xautoposter.posts', 'SELECT text FROM xautoposter.posts',
                      'SELECT evidence_json FROM xautoposter.posts', 'SELECT id FROM xautoposter.posts',
                      'SELECT reason FROM xautoposter.control', 'SELECT id FROM xcontrol.central_config',
                      'SELECT desired_json FROM xcontrol.central_config',
                      'SELECT updated_at FROM xcontrol.central_control',
                      'SELECT payload_json FROM xcontrol.central_tasks',
                      "UPDATE xcontrol.central_control SET desired_paused=0 WHERE id=1",
                      "UPDATE xautoposter.control SET paused=0 WHERE id=1",
                      "UPDATE xautoposter.posts SET status='published'",
                      "UPDATE xcontrol.central_release_lineage SET publication_owner='central'",
                      'DELETE FROM xcontrol.central_release_lineage',
                      'TRUNCATE xcontrol.central_release_lineage',
                      'ALTER TABLE xcontrol.central_release_lineage DISABLE ROW LEVEL SECURITY',
                      'SET ROLE xcontrol_worker'):
            with self.subTest(query=query):
                self.denied(self.observer, query)

    def test_reader_operator_worker_cannot_read_or_write_lineage(self):
        for role in ('xcontrol_reader', 'xcontrol_operator', 'xcontrol_worker'):
            db, _ = self.restricted(role)
            db.execute('SET ROLE ' + role)
            for query in ('SELECT * FROM xcontrol.central_release_lineage',
                          "UPDATE xcontrol.central_release_lineage SET publication_owner='central'",
                          'DELETE FROM xcontrol.central_release_lineage',
                          'SET ROLE xcontrol_release_observer'):
                with self.subTest(role=role, query=query):
                    self.denied(db, query)

    def test_core_rls_switches_legacy_writer_grants_and_existing_permissions_are_preserved(self):
        legacy, login = self.restricted()
        role = self.sql.Identifier(login)
        self.admin.conn.execute(self.sql.SQL('GRANT USAGE ON SCHEMA xautoposter TO {}').format(role))
        self.admin.conn.execute(self.sql.SQL('GRANT SELECT(id,paused),UPDATE(paused) '
            'ON xautoposter.control TO {}').format(role))
        before = self.admin.rows("SELECT oid,relrowsecurity,relforcerowsecurity FROM pg_class "
            "WHERE oid IN ('xautoposter.posts'::regclass,'xautoposter.control'::regclass) ORDER BY oid")
        legacy.execute('UPDATE xautoposter.control SET paused=0 WHERE id=1')
        self.reinstall()
        self.assertEqual(self.admin.rows("SELECT oid,relrowsecurity,relforcerowsecurity FROM pg_class "
            "WHERE oid IN ('xautoposter.posts'::regclass,'xautoposter.control'::regclass) ORDER BY oid"), before)
        legacy.execute('UPDATE xautoposter.control SET paused=1 WHERE id=1')
        self.assertEqual(legacy.one('SELECT paused FROM xautoposter.control WHERE id=1'), {'paused': 1})
        self.denied(legacy, 'SELECT text FROM xautoposter.posts')

    def test_observer_select_policy_also_works_when_core_rls_is_already_forced(self):
        self.seed_posts()
        for table in ('posts', 'control'):
            self.admin.execute(f'ALTER TABLE xautoposter.{table} ENABLE ROW LEVEL SECURITY')
            self.admin.execute(f'ALTER TABLE xautoposter.{table} FORCE ROW LEVEL SECURITY')
        self.reinstall()
        self.validate(self.observer)
        self.assertEqual(self.observer.one("SELECT COUNT(*) AS n FROM xautoposter.posts "
            "WHERE status IN ('sending','uncertain')"), {'n': 2})
        self.assertEqual(self.observer.one('SELECT paused FROM xautoposter.control WHERE id=1'), {'paused': 1})
        for table in ('central_control', 'central_switches', 'central_config', 'central_release_lineage'):
            self.assertEqual(self.admin.one('SELECT relrowsecurity,relforcerowsecurity '
                'FROM pg_class WHERE oid=?::regclass', ('xcontrol.' + table,)),
                {'relrowsecurity': True, 'relforcerowsecurity': True})

    def test_login_admin_flags_inheritance_and_extra_membership_are_rejected_before_set_role(self):
        for option in ('INHERIT', 'SUPERUSER', 'CREATEDB', 'CREATEROLE', 'REPLICATION', 'BYPASSRLS'):
            self.alter_login(option)
            try:
                with self.subTest(option=option):
                    self.reject_identity(self.observer)
                    self.assertEqual(self.observer.one('SELECT current_user AS name')['name'], self.observer_login)
            finally:
                self.alter_login('NO' + option)
        self.cluster.execute(self.sql.SQL('GRANT xcontrol_reader TO {}').format(self.sql.Identifier(self.observer_login)))
        try:
            self.reject_identity(self.observer)
        finally:
            self.cluster.execute(self.sql.SQL('REVOKE xcontrol_reader FROM {}').format(self.sql.Identifier(self.observer_login)))

    def test_preselected_role_admin_identity_and_owned_objects_are_rejected(self):
        self.reject_identity(self.admin)
        self.observer.execute('SET ROLE xcontrol_release_observer')
        self.reject_identity(self.observer)
        self.observer.execute('RESET ROLE')
        self.admin.conn.execute(self.sql.SQL('CREATE SCHEMA owned_fixture AUTHORIZATION {}').format(
            self.sql.Identifier(self.observer_login)))
        self.reject_identity(self.observer)

    def test_direct_login_column_write_and_group_write_are_rejected(self):
        self.admin.conn.execute(self.sql.SQL('GRANT UPDATE(paused) ON xautoposter.control TO {}').format(
            self.sql.Identifier(self.observer_login)))
        self.reject_identity(self.observer)
        self.admin.conn.execute(self.sql.SQL('REVOKE UPDATE(paused) ON xautoposter.control FROM {}').format(
            self.sql.Identifier(self.observer_login)))
        self.admin.execute('GRANT UPDATE(paused) ON xautoposter.control TO xcontrol_release_observer')
        self.reject_identity(self.observer)
        self.reinstall()
        self.validate(self.observer)
        self.denied(self.observer, 'UPDATE xautoposter.control SET paused=0')

    def test_group_parent_and_unsafe_group_identity_are_rejected(self):
        self.cluster.execute('GRANT xcontrol_reader TO xcontrol_release_observer')
        try:
            self.reject_identity(self.observer)
            with self.assertRaises(self.psycopg.errors.RaiseException):
                self.reinstall()
        finally:
            self.cluster.execute('REVOKE xcontrol_reader FROM xcontrol_release_observer')
            self.admin.execute('ROLLBACK')
        self.cluster.execute('ALTER ROLE xcontrol_release_observer INHERIT')
        try:
            self.reject_identity(self.observer)
            with self.assertRaises(self.psycopg.errors.RaiseException):
                self.reinstall()
        finally:
            self.cluster.execute('ALTER ROLE xcontrol_release_observer NOINHERIT')
            self.admin.execute('ROLLBACK')

    def test_install_removes_stale_observer_columns_and_lineage_default_grants(self):
        self.admin.execute('GRANT SELECT(text),UPDATE(status) ON xautoposter.posts TO xcontrol_release_observer')
        self.admin.execute('GRANT SELECT,UPDATE ON xcontrol.central_release_lineage TO xcontrol_worker')
        self.reinstall()
        self.validate(self.observer)
        self.denied(self.observer, 'SELECT text FROM xautoposter.posts')
        self.denied(self.observer, "UPDATE xautoposter.posts SET status='published'")
        worker, _ = self.restricted('xcontrol_worker')
        worker.execute('SET ROLE xcontrol_worker')
        self.denied(worker, "UPDATE xcontrol.central_release_lineage SET publication_owner='central'")

    def test_unsafe_public_read_and_restrictive_policy_fail_closed_without_changing_legacy_acl(self):
        self.admin.execute('GRANT SELECT(text) ON xautoposter.posts TO PUBLIC')
        try:
            with self.assertRaises(self.psycopg.errors.RaiseException):
                self.reinstall()
        finally:
            self.admin.execute('ROLLBACK')

        self.assertTrue(self.admin.one("SELECT has_column_privilege('xcontrol_release_observer',"
            "'xautoposter.posts','text','SELECT') AS yes")['yes'])
        self.admin.execute('REVOKE SELECT(text) ON xautoposter.posts FROM PUBLIC')
        self.admin.execute('CREATE POLICY fixture_restrictive ON xautoposter.posts AS RESTRICTIVE '
                           'FOR SELECT TO PUBLIC USING(false)')
        try:
            with self.assertRaises(self.psycopg.errors.RaiseException):
                self.reinstall()
        finally:
            self.admin.execute('ROLLBACK')

    def install_genuine_pg_stat_statements(self):
        # CREATE EXTENSION proves real catalog identity without requiring a
        # shared_preload_libraries change or a CI service restart. No statistics
        # function is executed by this metadata/privilege fixture.
        self.admin.execute('CREATE SCHEMA extensions')
        self.admin.execute('GRANT USAGE ON SCHEMA extensions TO PUBLIC')
        self.admin.execute('CREATE EXTENSION pg_stat_statements WITH SCHEMA extensions')
        members = self.admin.rows("SELECT c.relname,c.relkind,d.deptype,e.extname,e.extnamespace=n.oid AS exported "
            "FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "JOIN pg_depend d ON d.classid='pg_catalog.pg_class'::regclass AND d.objid=c.oid AND d.objsubid=0 "
            "JOIN pg_extension e ON d.refclassid='pg_catalog.pg_extension'::regclass AND e.oid=d.refobjid "
            "AND d.refobjsubid=0 AND d.deptype='e' WHERE e.extname='pg_stat_statements' "
            "AND c.relname IN ('pg_stat_statements','pg_stat_statements_info') ORDER BY c.relname")
        self.assertEqual(members, [{'relname': name, 'relkind': 'v', 'deptype': 'e',
            'extname': 'pg_stat_statements', 'exported': True}
            for name in ('pg_stat_statements', 'pg_stat_statements_info')])

    def statistics_acls(self):
        return self.admin.rows("SELECT 'schema' AS kind,nspname AS name,nspacl::text AS acl "
            "FROM pg_namespace WHERE nspname='extensions' UNION ALL "
            "SELECT 'relation',c.relname,c.relacl::text FROM pg_class c "
            "JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='extensions' UNION ALL "
            "SELECT 'column',c.relname||'.'||a.attname,a.attacl::text FROM pg_attribute a "
            "JOIN pg_class c ON c.oid=a.attrelid JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname='extensions' AND a.attnum>0 AND NOT a.attisdropped UNION ALL "
            "SELECT 'routine',p.oid::regprocedure::text,p.proacl::text FROM pg_proc p "
            "JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='extensions' ORDER BY kind,name")

    def refuse_statistics_fixture(self, blocker='reads'):
        self.observer.execute('RESET ROLE')
        self.observer.execute('SET default_transaction_read_only=off')
        self.reject_identity(self.observer)
        self.assertEqual(self.observer.one('SELECT current_user AS name')['name'], self.observer_login)
        try:
            with self.assertRaisesRegex(self.psycopg.errors.RaiseException, 'Effective release observer ' + blocker):
                self.reinstall()
        finally:
            self.admin.execute('ROLLBACK')

    def test_genuine_public_statistics_views_install_and_runtime_validate_without_acl_changes(self):
        self.install_genuine_pg_stat_statements()
        before = self.statistics_acls()
        lineage = self.admin.one('SELECT * FROM xcontrol.central_release_lineage')
        self.reinstall()
        self.validate(self.observer)
        self.assertEqual(self.statistics_acls(), before)
        self.assertEqual(self.admin.one('SELECT * FROM xcontrol.central_release_lineage'), lineage)
        self.assertFalse(self.observer.one("SELECT pg_has_role(session_user,'pg_read_all_stats','MEMBER') AS yes")['yes'])
        self.assertFalse(self.observer.one("SELECT pg_has_role(current_user,'pg_read_all_stats','MEMBER') AS yes")['yes'])
        for name in ('pg_stat_statements', 'pg_stat_statements_info'):
            self.assertTrue(self.admin.one("SELECT has_table_privilege('xcontrol_release_observer',?,'SELECT') AS yes",
                                          ('extensions.' + name,))['yes'])

    def test_statistics_spoof_names_and_detached_genuine_views_are_not_exempt(self):
        self.install_genuine_pg_stat_statements()
        self.admin.execute('CREATE SCHEMA statistics_impostor')
        self.admin.execute('GRANT USAGE ON SCHEMA statistics_impostor TO PUBLIC')
        for name in ('pg_stat_statements', 'pg_stat_statements_info'):
            with self.subTest(spoof=name):
                self.admin.execute(f'CREATE VIEW statistics_impostor.{name} AS SELECT text AS query FROM xautoposter.posts')
                self.admin.execute(f'GRANT SELECT ON statistics_impostor.{name} TO PUBLIC')
                before = self.statistics_acls()
                self.refuse_statistics_fixture()
                self.assertEqual(self.statistics_acls(), before)
                self.admin.execute(f'DROP VIEW statistics_impostor.{name}')
            with self.subTest(detached=name):
                self.admin.execute(f'ALTER EXTENSION pg_stat_statements DROP VIEW extensions.{name}')
                before = self.statistics_acls()
                self.refuse_statistics_fixture()
                self.assertEqual(self.statistics_acls(), before)
                self.admin.execute(f'ALTER EXTENSION pg_stat_statements ADD VIEW extensions.{name}')
        self.reinstall()
        self.validate(self.observer)

    def test_statistics_exception_never_allows_public_business_reads_or_any_view_writes(self):
        self.install_genuine_pg_stat_statements()
        for privilege, relation, blocker in (('SELECT(text)', 'xautoposter.posts', 'reads'),
                                            ('UPDATE', 'extensions.pg_stat_statements_info', 'writes')):
            with self.subTest(privilege=privilege):
                self.admin.execute(f'GRANT {privilege} ON {relation} TO PUBLIC')
                before = self.statistics_acls()
                self.refuse_statistics_fixture(blocker)
                self.assertEqual(self.statistics_acls(), before)
                self.assertTrue(self.admin.one("SELECT has_column_privilege('xcontrol_release_observer',"
                    "'xautoposter.posts','text','SELECT') AS yes")['yes'] if blocker == 'reads' else
                    self.admin.one("SELECT has_table_privilege('xcontrol_release_observer',"
                        "'extensions.pg_stat_statements_info','UPDATE') AS yes")['yes'])
                self.admin.execute(f'REVOKE {privilege} ON {relation} FROM PUBLIC')
        self.reinstall()
        self.validate(self.observer)

    def test_runtime_rejects_direct_login_or_group_business_reads_with_genuine_statistics(self):
        self.install_genuine_pg_stat_statements()
        before = self.statistics_acls()
        for grantee in (self.observer_login, 'xcontrol_release_observer'):
            self.admin.conn.execute(self.sql.SQL('GRANT SELECT(text) ON xautoposter.posts TO {}').format(
                self.sql.Identifier(grantee)))
            self.observer.execute('RESET ROLE')
            self.observer.execute('SET default_transaction_read_only=off')
            self.reject_identity(self.observer)
            self.assertEqual(self.observer.one('SELECT current_user AS name')['name'], self.observer_login)
            self.admin.conn.execute(self.sql.SQL('REVOKE SELECT(text) ON xautoposter.posts FROM {}').format(
                self.sql.Identifier(grantee)))
        self.assertEqual(self.statistics_acls(), before)
        self.validate(self.observer)

    def non_super_installer(self):
        installer, login = self.restricted()
        outside, outside_login = self.restricted()
        self.cluster.execute(self.sql.SQL('ALTER ROLE {} CREATEROLE').format(self.sql.Identifier(login)))
        self.admin.conn.execute(self.sql.SQL('GRANT CREATE ON DATABASE {} TO {}').format(
            self.sql.Identifier(self.database), self.sql.Identifier(login)))
        for schema in ('xautoposter', 'xcontrol'):
            self.admin.conn.execute(self.sql.SQL('ALTER SCHEMA {} OWNER TO {}').format(
                self.sql.Identifier(schema), self.sql.Identifier(login)))
        objects = self.admin.rows("SELECT n.nspname,c.relname,c.relkind FROM pg_class c "
            "JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname IN ('xautoposter','xcontrol') "
            "AND c.relkind IN ('r','p','v','m','S','f') ORDER BY CASE WHEN c.relkind='S' THEN 1 ELSE 0 END,c.oid")
        for item in objects:
            kind = {'r': 'TABLE', 'p': 'TABLE', 'v': 'VIEW', 'm': 'MATERIALIZED VIEW',
                    'S': 'SEQUENCE', 'f': 'FOREIGN TABLE'}[item['relkind']]
            self.admin.conn.execute(self.sql.SQL('ALTER ' + kind + ' {}.{} OWNER TO {}').format(
                self.sql.Identifier(item['nspname']), self.sql.Identifier(item['relname']), self.sql.Identifier(login)))
        for item in self.admin.rows("SELECT p.oid::regprocedure::text AS signature FROM pg_proc p "
                "JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname IN ('xautoposter','xcontrol')"):
            self.admin.conn.execute(self.sql.SQL('ALTER ROUTINE {} OWNER TO {}').format(
                self.sql.SQL(item['signature']), self.sql.Identifier(login)))
        self.admin.conn.execute(self.sql.SQL('CREATE SCHEMA outside_vault AUTHORIZATION {}').format(
            self.sql.Identifier(outside_login)))
        for query in ('CREATE TABLE outside_vault.private_data(id INTEGER,secret TEXT)',
                      'CREATE SEQUENCE outside_vault.private_sequence',
                      "CREATE FUNCTION outside_vault._crypto_aead_det_encrypt(bytea,text,bytea) "
                      "RETURNS bytea LANGUAGE sql IMMUTABLE AS 'SELECT $1'"):
            self.admin.execute(query)
        for kind, name in (('TABLE', 'private_data'), ('SEQUENCE', 'private_sequence'),
                           ('FUNCTION', '_crypto_aead_det_encrypt(bytea,text,bytea)')):
            self.admin.conn.execute(self.sql.SQL('ALTER ' + kind + ' outside_vault.' + name + ' OWNER TO {}').format(
                self.sql.Identifier(outside_login)))
        self.admin.execute('REVOKE ALL ON FUNCTION outside_vault._crypto_aead_det_encrypt(bytea,text,bytea) FROM PUBLIC')
        self.admin.conn.execute(self.sql.SQL('GRANT USAGE ON SCHEMA outside_vault TO {}').format(self.sql.Identifier(login)))
        actual = installer.one('SELECT session_user AS login,current_user AS current_name,rolsuper,rolcreaterole,rolbypassrls '
                               'FROM pg_roles WHERE rolname=session_user')
        self.assertEqual(actual, {'login': login, 'current_name': login, 'rolsuper': False,
                                  'rolcreaterole': True, 'rolbypassrls': False})
        self.assertFalse(installer.one('SELECT pg_has_role(session_user,?,\'MEMBER\') AS member', (outside_login,))['member'])
        self.assertFalse(installer.one("SELECT has_function_privilege(session_user,"
            "'outside_vault._crypto_aead_det_encrypt(bytea,text,bytea)','EXECUTE') AS allowed")['allowed'])
        self.assertEqual(installer.one("SELECT nspowner=(SELECT oid FROM pg_roles WHERE rolname=session_user) "
                                       "AS owns FROM pg_namespace WHERE nspname='xcontrol'"), {'owns': True})
        return installer, outside

    def outside_acls(self):
        return self.admin.rows("SELECT 'schema' AS kind,n.nspname AS name,n.nspacl::text AS acl "
            "FROM pg_namespace n WHERE n.nspname='outside_vault' UNION ALL "
            "SELECT 'relation',c.relname,c.relacl::text FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname='outside_vault' UNION ALL "
            "SELECT 'column',c.relname||'.'||a.attname,a.attacl::text FROM pg_attribute a "
            "JOIN pg_class c ON c.oid=a.attrelid JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname='outside_vault' AND a.attnum>0 AND NOT a.attisdropped UNION ALL "
            "SELECT 'routine',p.oid::regprocedure::text,p.proacl::text FROM pg_proc p "
            "JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='outside_vault' ORDER BY kind,name")

    def test_non_super_installer_skips_unrelated_extension_acls_and_preserves_lineage(self):
        installer, _ = self.non_super_installer()
        before = self.outside_acls()
        installer.conn.execute(self.install, prepare=False)
        lineage = self.admin.one('SELECT * FROM xcontrol.central_release_lineage')
        self.assertEqual(lineage['publication_owner'], 'unknown')
        self.assertEqual(self.outside_acls(), before)
        installer.conn.execute(self.install, prepare=False)
        self.assertEqual(self.admin.one('SELECT * FROM xcontrol.central_release_lineage'), lineage)
        self.assertEqual(self.outside_acls(), before)
        observer, _ = self.restricted('xcontrol_release_observer')
        self.validate(observer)
        self.assertEqual(observer.one('SELECT paused FROM xautoposter.control WHERE id=1'), {'paused': 1})
        # Skipping unrelated direct-ACL cleanup must not bypass PUBLIC safety.
        for privilege, blocker in (('SELECT', 'reads'), ('UPDATE', 'writes')):
            self.admin.execute('GRANT ' + privilege + ' ON outside_vault.private_data TO PUBLIC')
            public_acl = self.outside_acls()
            try:
                with self.subTest(privilege=privilege), self.assertRaisesRegex(
                        self.psycopg.errors.RaiseException, 'Effective release observer ' + blocker):
                    installer.conn.execute(self.install, prepare=False)
            finally:
                installer.execute('ROLLBACK')
            self.assertEqual(self.outside_acls(), public_acl)
            self.assertEqual(self.admin.one('SELECT * FROM xcontrol.central_release_lineage'), lineage)
            self.admin.execute('REVOKE ' + privilege + ' ON outside_vault.private_data FROM PUBLIC')

    def test_non_super_installer_cleans_owned_direct_schema_column_sequence_and_routine_acls(self):
        installer, _ = self.non_super_installer()
        installer.conn.execute(self.install, prepare=False)
        for query in ('GRANT CREATE ON SCHEMA xautoposter TO xcontrol_release_observer',
                'GRANT SELECT ON xautoposter.topics TO xcontrol_release_observer',
                'GRANT SELECT(text),UPDATE(status) ON xautoposter.posts TO xcontrol_release_observer',
                'CREATE SEQUENCE xautoposter.release_fixture_sequence',
                'GRANT ALL ON SEQUENCE xautoposter.release_fixture_sequence TO xcontrol_release_observer',
                "CREATE FUNCTION xcontrol.release_fixture_routine() RETURNS INTEGER LANGUAGE sql AS 'SELECT 1'",
                'REVOKE ALL ON FUNCTION xcontrol.release_fixture_routine() FROM PUBLIC',
                'GRANT EXECUTE ON FUNCTION xcontrol.release_fixture_routine() TO xcontrol_release_observer'):
            installer.execute(query)
        # The historical column ACL must be discovered without a table grant.
        self.assertFalse(self.admin.one("SELECT EXISTS(SELECT FROM pg_class c CROSS JOIN LATERAL "
            "aclexplode(c.relacl) a WHERE c.oid='xautoposter.posts'::regclass "
            "AND a.grantee=(SELECT oid FROM pg_roles WHERE rolname='xcontrol_release_observer')) AS yes")['yes'])
        installer.conn.execute(self.install, prepare=False)
        for query in ("SELECT has_schema_privilege('xcontrol_release_observer','xautoposter','CREATE') AS yes",
                "SELECT has_table_privilege('xcontrol_release_observer','xautoposter.topics','SELECT') AS yes",
                "SELECT has_column_privilege('xcontrol_release_observer','xautoposter.posts','text','SELECT') AS yes",
                "SELECT has_column_privilege('xcontrol_release_observer','xautoposter.posts','status','UPDATE') AS yes",
                "SELECT has_sequence_privilege('xcontrol_release_observer','xautoposter.release_fixture_sequence','USAGE') AS yes",
                "SELECT has_function_privilege('xcontrol_release_observer','xcontrol.release_fixture_routine()','EXECUTE') AS yes"):
            self.assertFalse(self.admin.one(query)['yes'])
        observer, _ = self.restricted('xcontrol_release_observer')
        self.validate(observer)

    def test_non_super_installer_rejects_outside_direct_grant_errors_and_warning_only_residue(self):
        installer, _ = self.non_super_installer()
        installer.conn.execute(self.install, prepare=False)
        lineage = self.admin.one('SELECT * FROM xcontrol.central_release_lineage')
        self.admin.execute('GRANT EXECUTE ON FUNCTION outside_vault._crypto_aead_det_encrypt(bytea,text,bytea) '
                           'TO xcontrol_release_observer')
        for public_execute in (False, True):
            if public_execute:
                self.admin.execute('GRANT EXECUTE ON FUNCTION outside_vault._crypto_aead_det_encrypt(bytea,text,bytea) TO PUBLIC')
            before = self.outside_acls()
            with self.subTest(public_execute=public_execute):
                try:
                    expected = self.psycopg.errors.RaiseException if public_execute else self.psycopg.errors.InsufficientPrivilege
                    with self.assertRaises(expected) as error:
                        installer.conn.execute(self.install, prepare=False)
                    if public_execute:
                        self.assertIn('Residual direct release observer grants', str(error.exception))
                finally:
                    installer.execute('ROLLBACK')
                self.assertEqual(self.outside_acls(), before)
                self.assertEqual(self.admin.one('SELECT * FROM xcontrol.central_release_lineage'), lineage)
                self.assertEqual(self.admin.one("SELECT relrowsecurity,relforcerowsecurity FROM pg_class "
                    "WHERE oid='xcontrol.central_release_lineage'::regclass"),
                    {'relrowsecurity': True, 'relforcerowsecurity': True})


if __name__ == '__main__':
    unittest.main()
