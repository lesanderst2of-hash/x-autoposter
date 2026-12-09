"""Native PostgreSQL parity and private-role fixtures; loopback test targets only."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
import importlib.util
import os
from pathlib import Path
import threading
import unittest
from urllib.parse import urlsplit
import uuid

from test_central_control import NOW, operation
from xautoposter.central_control import CentralControlError, Store
from xautoposter.database import Database

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.environ.get('TEST_DATABASE_URL') and importlib.util.find_spec('psycopg'),
                     'Needs disposable local PostgreSQL TEST_DATABASE_URL')
class CentralControlPostgresTests(unittest.TestCase):
    def setUp(self):
        import psycopg
        from psycopg import sql
        self.psycopg, self.sql = psycopg, sql
        self.url = os.environ['TEST_DATABASE_URL']
        parsed = urlsplit(self.url)
        if parsed.scheme not in ('postgres', 'postgresql') or parsed.hostname not in ('127.0.0.1', 'localhost') or 'test' not in parsed.path:
            self.fail('This fixture only accepts a disposable loopback test database')
        self.db = Database(self.url)
        self.addCleanup(self.db.close)
        self.assertTrue(self.db.pg, 'Control fixture must use native PostgreSQL')
        self.schema = 'central_' + uuid.uuid4().hex
        self.reader, self.operator, self.worker = [self.schema + '_' + role for role in ('reader', 'operator', 'worker')]
        self.install = (ROOT / 'sql/central-control-install.sql').read_text().replace('xcontrol', self.schema)
        self.db.conn.execute(self.install, prepare=False)
        self.addCleanup(self.cleanup_fixture)
        self.store = Store(self.db)
        self.store.prefix = self.schema + '.'

    def cleanup_fixture(self):
        self.db.conn.execute('RESET ROLE')
        self.db.conn.execute(self.sql.SQL('DROP SCHEMA IF EXISTS {} CASCADE').format(self.sql.Identifier(self.schema)))
        for role in (self.reader, self.operator, self.worker):
            self.db.conn.execute(self.sql.SQL('DROP ROLE IF EXISTS {}').format(self.sql.Identifier(role)))

    @contextmanager
    def as_role(self, role):
        self.db.conn.execute(self.sql.SQL('SET ROLE {}').format(self.sql.Identifier(role)))
        try:
            yield
        finally:
            self.db.conn.execute('RESET ROLE')

    def denied(self, query, params=()):
        with self.assertRaises(self.psycopg.errors.InsufficientPrivilege):
            with self.db.transaction():
                self.db.execute(query.replace('xcontrol.', self.schema + '.'), params)

    def test_operator_cannot_cancel_studio_without_workbench_privileges(self):
        accepted = self.store.enqueue_task(kind='publish_studio', payload={'publication_id': operation()},
            operation_id=operation(), now=NOW, actor='studio:' + 'a' * 64, config_version=1, max_attempts=1)
        for status in ('queued', 'running'):
            if status == 'running':
                self.store.claim(now=NOW, lease_seconds=300, kinds=['publish_studio'])
            task = self.store.task(accepted['task_id'])
            tables = ('tasks', 'operations', 'audit', 'events')
            before = {name: self.db.rows(f'SELECT * FROM {self.store.table(name)}') for name in tables}
            with self.as_role(self.operator):
                for method in (self.store.cancel_task, self.store.request_cancel):
                    with self.assertRaisesRegex(CentralControlError, 'task_not_cancellable'):
                        method(task_id=task['id'], expected_revision=task['revision'],
                               operation_id=operation(), now=NOW)
            self.assertEqual({name: self.db.rows(f'SELECT * FROM {self.store.table(name)}') for name in tables}, before)

    def test_operator_desired_worker_observed_and_reader_cannot_mutate(self):
        self.store.apply_config(version=1, now=NOW)
        self.store.set_switch(module='global', paused=False, expected_revision=1, operation_id=operation(), now=NOW)
        with self.as_role(self.operator):
            response = self.store.set_publication(paused=False, expected_revision=1, operation_id=operation(), now=NOW)
            self.assertEqual(response['desired']['revision'], 2)
            self.assertIsNone(self.store.state(NOW)['publication']['observed_at'])
            self.denied('UPDATE xcontrol.central_control SET observed_revision=2,observed_paused=0,observed_at=? WHERE id=1', ('2026-10-26T12:00:00.000Z',))
            self.denied("INSERT INTO xcontrol.central_modules(module,observed_at,status,error_code) VALUES('publisher',?,'ok',NULL)", ('2026-10-26T12:00:00.000Z',))
        with self.as_role(self.worker):
            self.assertTrue(self.store.publication_guard(NOW))
            self.denied('UPDATE xcontrol.central_control SET desired_paused=1 WHERE id=1')
            self.denied('UPDATE xcontrol.central_control SET revision=revision+1 WHERE id=1')
        with self.as_role(self.reader):
            self.assertEqual(self.store.state(NOW)['publication']['status'], 'observed')
            self.denied('UPDATE xcontrol.central_control SET desired_paused=1 WHERE id=1')
            self.denied("INSERT INTO xcontrol.central_events VALUES(999,'control_requested',NULL,NULL,?)", ('2026-10-26T12:00:00.000Z',))

    def test_task_leases_native_parity_cas_idempotency_and_late_token_fencing(self):
        with self.as_role(self.operator):
            self.store.set_publication(paused=False, expected_revision=1, operation_id=operation(), now=NOW)
            op = operation()
            accepted = self.store.enqueue_diagnostic(operation_id=op, now=NOW)
            self.assertEqual(accepted, self.store.enqueue_diagnostic(operation_id=op, now=NOW))
            self.assertEqual(self.store.task(accepted['task_id'])['revision'], 1)
            self.denied('SELECT lease_token FROM xcontrol.central_tasks')
            self.denied("UPDATE xcontrol.central_tasks SET status='succeeded',result_json='{}' WHERE id=?", (accepted['task_id'],))
        with self.as_role(self.worker):
            old = self.store.claim(now=NOW)
            self.assertIsNone(self.store.claim(now=NOW))
            self.assertEqual(self.store.recover_expired(NOW + timedelta(seconds=30)), 1)
            new = self.store.claim(now=NOW + timedelta(seconds=30))
            with self.assertRaisesRegex(CentralControlError, '^lease_lost$'):
                self.store.finish(task_id=old['id'], lease_token=old['lease_token'], now=NOW + timedelta(seconds=30))
            done = self.store.finish(task_id=new['id'], lease_token=new['lease_token'], now=NOW + timedelta(seconds=30))
            self.assertEqual(done['status'], 'succeeded')
            self.assertEqual(done['result']['external_calls'], 0)
            self.assertEqual(done['result']['publication_revision'], 2)
            self.denied("INSERT INTO xcontrol.central_tasks(id,kind,status,revision,attempt,created_at,updated_at) VALUES(?,'diagnostic_snapshot','queued',1,0,?,?)", (operation(), '2026-10-26T12:00:00.000Z', '2026-10-26T12:00:00.000Z'))
        with self.as_role(self.reader):
            self.assertEqual(self.store.task(new['id'])['status'], 'succeeded')
            self.assertNotIn('lease_token', self.store.task(new['id']))
            self.denied('SELECT lease_token FROM xcontrol.central_tasks')

    def test_operator_cancels_only_queued_tasks_and_cannot_forge_execution(self):
        with self.as_role(self.operator):
            response = self.store.enqueue_diagnostic(operation_id=operation(), now=NOW)
            task_id = response['task_id']
            self.denied("UPDATE xcontrol.central_tasks SET status='running',lease_token=?,lease_expires_at=? WHERE id=?",
                        (operation(), '2026-10-26T12:01:00.000Z', task_id))
            self.assertEqual(self.store.cancel_task(task_id=task_id, expected_revision=1, operation_id=operation(), now=NOW)['status'], 'cancelled')
            # USING hides the cancelled row before UPDATE; unlike a WITH CHECK
            # violation, denial therefore returns zero rows rather than an error.
            unchanged = self.db.execute(
                f"UPDATE {self.schema}.central_tasks SET status='queued',error_code=NULL WHERE id=?",
                (task_id,))
            self.assertEqual(unchanged.rowcount, 0)
            self.assertEqual(self.store.task(task_id)['status'], 'cancelled')
            self.denied("INSERT INTO xcontrol.central_events VALUES(99,'task_succeeded',?,3,?)", (task_id, '2026-10-26T12:00:00.000Z'))

    def test_all_tables_force_rls_no_public_acl_and_roles_have_no_owner_capabilities(self):
        tables = self.db.rows('SELECT c.relname,c.relrowsecurity,c.relforcerowsecurity FROM pg_class c '
            "JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=? AND c.relkind='r'", (self.schema,))
        self.assertEqual(len(tables), 11)
        self.assertTrue(all(row['relrowsecurity'] and row['relforcerowsecurity'] for row in tables))
        roles = self.db.rows('SELECT rolname,rolcanlogin,rolsuper,rolcreaterole,rolcreatedb,rolreplication,rolbypassrls '
                             'FROM pg_roles WHERE rolname IN (?,?,?)', (self.reader, self.operator, self.worker))
        self.assertEqual(len(roles), 3)
        self.assertTrue(all(not any(value for key, value in role.items() if key != 'rolname') for role in roles))
        with self.as_role(self.reader):
            self.denied('DELETE FROM xcontrol.central_control')
            with self.assertRaises(self.psycopg.errors.InsufficientPrivilege):
                with self.db.transaction():
                    self.db.conn.execute(self.sql.SQL('CREATE TABLE {}.forbidden(id int)').format(self.sql.Identifier(self.schema)))
        # PUBLIC ACLs are inspectable even on a fixture database with no Supabase API roles.
        public = self.db.rows('SELECT a.privilege_type FROM pg_namespace n '
            'CROSS JOIN LATERAL aclexplode(n.nspacl) a WHERE n.nspname=? AND a.grantee=0', (self.schema,))
        self.assertEqual(public, [])
        with self.assertRaisesRegex(CentralControlError, '^explicit_production_migration_required$'):
            self.store.initialize_local()

    def test_install_is_repeatable_revokes_prior_column_grants_and_preserves_state(self):
        with self.as_role(self.operator):
            self.store.set_publication(paused=False, expected_revision=1, operation_id=operation(), now=NOW)
        self.db.conn.execute(self.sql.SQL('GRANT UPDATE(desired_paused) ON {}.central_control TO {}').format(
            self.sql.Identifier(self.schema), self.sql.Identifier(self.worker)))
        self.db.conn.execute(self.sql.SQL('GRANT UPDATE(observed_at) ON {}.central_control TO {}').format(
            self.sql.Identifier(self.schema), self.sql.Identifier(self.operator)))
        self.db.conn.execute(self.install, prepare=False)
        self.assertFalse(self.store.state(NOW)['publication']['desired_paused'])
        self.assertEqual(self.store.state(NOW)['publication']['revision'], 2)
        with self.as_role(self.worker):
            self.denied('UPDATE xcontrol.central_control SET desired_paused=1 WHERE id=1')
        with self.as_role(self.operator):
            self.denied('UPDATE xcontrol.central_control SET observed_at=? WHERE id=1', ('2026-10-26T12:00:00.000Z',))

    def test_install_rejects_reused_login_or_bypassrls_roles(self):
        for unsafe, safe in (('LOGIN', 'NOLOGIN'), ('BYPASSRLS', 'NOBYPASSRLS')):
            self.db.conn.execute(self.sql.SQL('ALTER ROLE {} ' + unsafe).format(self.sql.Identifier(self.reader)))
            try:
                with self.assertRaises(self.psycopg.errors.RaiseException):
                    self.db.conn.execute(self.install, prepare=False)
                self.db.conn.execute('ROLLBACK')
            finally:
                self.db.conn.execute(self.sql.SQL('ALTER ROLE {} ' + safe).format(self.sql.Identifier(self.reader)))

    def test_extended_config_switch_audit_budget_permissions_and_generic_tasks(self):
        with self.as_role(self.operator):
            self.store.set_switch(module='global', paused=False, expected_revision=1,
                operation_id=operation(), actor='owner:alice', now=NOW)
            self.store.set_config(value={'gemini': {'style': '中文解释'}}, expected_version=1,
                operation_id=operation(), actor='owner:alice', now=NOW)
            accepted = self.store.enqueue_task(kind='build_topics', payload={'limit': 5},
                operation_id=operation(), actor='owner:alice', config_version=2, now=NOW)
            self.denied('UPDATE xcontrol.central_switches SET observed_revision=2 WHERE module=?', ('global',))
            self.denied('UPDATE xcontrol.central_config SET applied_version=2 WHERE id=1')
            self.denied("UPDATE xcontrol.central_budget SET amount_micros=0")
            self.assertEqual(self.store.audit()[0]['actor'], 'owner:alice')
        with self.as_role(self.worker):
            self.assertEqual(self.store.apply_config(version=2, now=NOW)['status'], 'applied')
            self.assertTrue(self.store.side_effect_guard(module='gemini_text', action='generate', now=NOW, config_version=2))
            self.store.heartbeat(module='server', status='ok', now=NOW, details={'lane': 'management', 'AUTOPOST_ENABLED': False})
            task = self.store.claim(now=NOW)
            self.assertEqual(task['id'], accepted['task_id'])
            self.assertEqual(task['payload'], {'limit': 5})
            self.assertEqual(self.store.finish_result(task_id=task['id'], lease_token=task['lease_token'],
                now=NOW, result={'topics': 5})['result'], {'topics': 5})
            reservation = self.store.reserve_call_budget(reservation_id=operation(), provider='tikhub',
                amount_micros=10, daily_limit_micros=10, monthly_limit_micros=20, now=NOW)
            self.assertTrue(reservation['reserved_new'])
            self.store.settle_budget(reservation_id=reservation['daily_id'], actual_micros=None, uncertain=True, now=NOW)
            self.denied('UPDATE xcontrol.central_config SET desired_version=3 WHERE id=1')
            self.denied('UPDATE xcontrol.central_switches SET desired_paused=1 WHERE module=?', ('global',))
        with self.as_role(self.reader):
            self.assertEqual(self.store.config_state()['applied_version'], 2)
            self.assertEqual(next(item for item in self.store.state(NOW)['modules'] if item['module']=='server')['details']['lane'], 'management')
            self.denied("UPDATE xcontrol.central_modules SET details_json='{}'")
            self.assertEqual(self.store.task(task['id'])['actor'], 'owner:alice')
            self.denied('UPDATE xcontrol.central_budget SET actual_micros=0')

    def test_worker_planner_can_create_only_system_jobs_and_cannot_forge_owner_proof(self):
        with self.as_role(self.worker):
            response = self.store.enqueue_task(kind='collect_tikhub', payload={'platform': 'x'},
                operation_id=operation(), actor='system:planner', now=NOW)
            self.assertEqual(self.store.task(response['task_id'])['actor'], 'system:planner')
            for actor, kind, payload in (
                    ('owner:forged', 'generate_text', {'topic_id': operation()}),
                    ('system:planner', 'service_action', {'module': 'publisher', 'action': 'start'}),
                    ('owner:forged', 'approve_draft', {'draft_id': operation(), 'expected_revision': 1,
                         'account_id': 'account', 'channel_id': 'channel'})):
                with self.assertRaisesRegex(CentralControlError, '^central_control_unavailable$'):
                    self.store.enqueue_task(kind=kind, payload=payload, operation_id=operation(), actor=actor, now=NOW)
            self.denied('INSERT INTO xcontrol.central_owner_approvals '
                '(task_id,operation_id,draft_id,revision,actor,account_id,channel_id,created_at) '
                'VALUES(?,?,?,?,?,?,?,?)', (response['task_id'], operation(), operation(), 1,
                    'owner:forged', 'account', 'channel', '2026-10-26T12:00:00.000Z'))
        with self.as_role(self.operator):
            payload = {'draft_id': operation(), 'expected_revision': 1, 'account_id': 'account', 'channel_id': 'channel'}
            accepted = self.store.enqueue_task(kind='approve_draft', payload=payload,
                operation_id=operation(), actor='owner:alice', now=NOW)
            self.assertEqual(self.db.one(f'SELECT actor FROM {self.schema}.central_owner_approvals WHERE task_id=?',
                (accepted['task_id'],))['actor'], 'owner:alice')
            self.denied('UPDATE xcontrol.central_owner_approvals SET revision=2')
            self.denied('DELETE FROM xcontrol.central_owner_approvals')
        with self.as_role(self.worker):
            self.assertEqual(self.db.one(f'SELECT actor FROM {self.schema}.central_owner_approvals WHERE task_id=?',
                (accepted['task_id'],))['actor'], 'owner:alice')
            self.denied('UPDATE xcontrol.central_owner_approvals SET actor=?', ('owner:forged',))

    def test_operator_requests_running_cancellation_worker_observes_without_forging_owner_intent(self):
        with self.as_role(self.operator):
            receipt = self.store.enqueue_task(kind='build_topics', payload={}, operation_id=operation(), now=NOW)
        with self.as_role(self.worker):
            task = self.store.claim(now=NOW)
            self.denied('UPDATE xcontrol.central_tasks SET cancel_requested=1 WHERE id=?', (task['id'],))
        with self.as_role(self.operator):
            response = self.store.request_cancel(task_id=receipt['task_id'], expected_revision=task['revision'],
                operation_id=operation(), actor='owner:alice', now=NOW)
            self.assertEqual(response['status'], 'cancel_requested')
        with self.as_role(self.worker):
            self.assertEqual(self.store.finish_result(task_id=task['id'], lease_token=task['lease_token'],
                now=NOW, error_code='lease_lost')['status'], 'cancelled')

    def test_explicit_install_upgrades_m1_task_allowlist_and_payload_columns(self):
        # This is a fresh disposable schema. Remove the modern owner-proof FK
        # and task-dependent planner policies to reconstruct the actual M1 table;
        # the explicit installer must recreate all modern dependencies afterward.
        self.db.conn.execute(f'DROP TABLE {self.schema}.central_owner_approvals')
        self.db.conn.execute(f'DROP TABLE {self.schema}.central_tasks CASCADE')
        self.db.conn.execute(f"""CREATE TABLE {self.schema}.central_tasks (
            id TEXT PRIMARY KEY,kind TEXT NOT NULL CHECK(kind='diagnostic_snapshot'),
            status TEXT NOT NULL CHECK(status IN ('queued','running','succeeded','failed','cancelled')),
            revision INTEGER NOT NULL CHECK(revision>=1),attempt INTEGER NOT NULL DEFAULT 0 CHECK(attempt>=0),
            created_at TEXT NOT NULL,updated_at TEXT NOT NULL,lease_token TEXT,lease_expires_at TEXT,
            error_code TEXT,result_json TEXT,
            CHECK((status='running' AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL)
              OR (status<>'running' AND lease_token IS NULL AND lease_expires_at IS NULL)),
            CHECK((status='succeeded' AND result_json IS NOT NULL AND error_code IS NULL)
              OR (status='failed' AND result_json IS NULL AND error_code='diagnostic_failed')
              OR (status='cancelled' AND result_json IS NULL AND error_code='task_cancelled')
              OR (status IN ('queued','running') AND result_json IS NULL AND error_code IS NULL)))""")
        self.db.conn.execute(self.install, prepare=False)
        with self.as_role(self.operator):
            self.store.enqueue_task(kind='generate_text', payload={'topic_id': operation()},
                operation_id=operation(), now=NOW)
        with self.as_role(self.worker):
            task = self.store.claim(now=NOW)
            self.store.recover_expired(NOW + timedelta(seconds=30))
            self.assertEqual(self.store.task(task['id'])['status'], 'uncertain')

    def test_reinstall_does_not_revoke_unrelated_content_table_permissions(self):
        self.db.conn.execute(f'CREATE TABLE {self.schema}.central_content_probe(id INTEGER)')
        self.db.conn.execute(f'GRANT SELECT ON {self.schema}.central_content_probe TO {self.reader}')
        self.db.conn.execute(self.install, prepare=False)
        with self.as_role(self.reader):
            self.assertEqual(self.db.rows(f'SELECT * FROM {self.schema}.central_content_probe'), [])

    def test_concurrent_claims_and_identical_operation_ids_are_serialized(self):
        def parallel(action, role):
            barrier = threading.Barrier(2)
            def work(index):
                db = Database(self.url)
                self.assertTrue(db.pg, 'Concurrent claim fixture must use native PostgreSQL')
                store = Store(db)
                store.prefix = self.schema + '.'
                try:
                    db.conn.execute(self.sql.SQL('SET ROLE {}').format(self.sql.Identifier(role)))
                    barrier.wait(timeout=5)
                    return action(store, index)
                finally:
                    db.close()
            with ThreadPoolExecutor(max_workers=2) as pool:
                return list(pool.map(work, (0, 1)))
        op = operation()
        accepted = parallel(lambda store, _: store.enqueue_diagnostic(operation_id=op, now=NOW), self.operator)
        self.assertEqual(accepted[0], accepted[1])
        claimed = parallel(lambda store, _: store.claim(now=NOW), self.worker)
        self.assertEqual(sum(isinstance(row, dict) for row in claimed), 1)
        self.assertIn(None, claimed)

    def test_configuration_history_is_owner_append_only_worker_and_reader_read_only(self):
        with self.as_role(self.operator):
            op = operation()
            initial = self.store.set_config(value={'gemini': {'style': 'owner version'}},
                expected_version=1, operation_id=op, actor='owner:alice', now=NOW)
            self.assertEqual(initial, self.store.set_config(value={'gemini': {'style': 'owner version'}},
                expected_version=1, operation_id=op, actor='owner:alice', now=NOW))
            self.denied('UPDATE xcontrol.central_config_versions SET actor=?', ('owner:forged',))
            self.denied('DELETE FROM xcontrol.central_config_versions')
            # Even a syntactically valid operation cannot append a non-current
            # snapshot or falsely claim that the installer created it.
            self.denied('INSERT INTO xcontrol.central_config_versions'
                '(version,config_json,created_at,actor) VALUES(3,?,?,?)',
                ('{}', '2026-10-26T12:00:00.000Z', 'system:bootstrap'))
        with self.as_role(self.worker):
            self.assertEqual(self.store.config_version(2)['actor'], 'owner:alice')
            self.store.apply_config(version=2, now=NOW)
            self.denied('INSERT INTO xcontrol.central_config_versions'
                '(version,config_json,created_at,actor) VALUES(3,?,?,?)',
                ('{}', '2026-10-26T12:00:00.000Z', 'system:bootstrap'))
            self.denied('UPDATE xcontrol.central_config_versions SET config_json=?', ('{}',))
            self.denied('DELETE FROM xcontrol.central_config_versions')
        with self.as_role(self.operator):
            result = self.store.restore_config(version=1, expected_version=2, operation_id=operation(),
                actor='owner:alice', now=NOW)
            self.assertEqual(result['desired_version'], 3)
            self.assertEqual(self.store.config_version(3)['restored_from'], 1)
            self.assertEqual(self.store.config_state()['applied_version'], 2)
            self.assertTrue(self.store.state(NOW)['publication']['desired_paused'])
        with self.as_role(self.reader):
            self.assertEqual([row['version'] for row in self.store.config_history()['items']], [3, 2, 1])
            self.assertNotIn('value', self.store.config_history()['items'][0])
            self.denied('UPDATE xcontrol.central_config_versions SET actor=?', ('owner:forged',))
            self.denied('DELETE FROM xcontrol.central_config_versions')

    def test_history_explicit_upgrade_keeps_only_real_snapshots_and_revokes_historical_grants(self):
        self.db.conn.execute(f'DROP TABLE {self.schema}.central_config_versions')
        self.db.execute(f'UPDATE {self.schema}.central_config SET desired_version=9,desired_json=?,updated_at=?,'
            'applied_version=4,applied_json=?,applied_at=? WHERE id=1',
            ('{"gemini":{"style":"desired"}}', '2026-10-26T12:00:00.000Z',
             '{"gemini":{"style":"applied"}}', '2026-10-25T12:00:00.000Z'))
        self.db.conn.execute(self.install, prepare=False)
        self.assertEqual([row['version'] for row in self.store.config_history()['items']], [9, 4])
        self.db.conn.execute(f'GRANT INSERT,UPDATE,DELETE ON {self.schema}.central_config_versions TO {self.worker}')
        self.db.conn.execute(f'GRANT UPDATE(config_json) ON {self.schema}.central_config_versions TO {self.operator}')
        self.db.conn.execute(self.install, prepare=False)
        self.db.conn.execute(self.install, prepare=False)
        with self.as_role(self.worker):
            self.denied('UPDATE xcontrol.central_config_versions SET config_json=?', ('{}',))
            self.denied('DELETE FROM xcontrol.central_config_versions')
            self.denied('INSERT INTO xcontrol.central_config_versions'
                '(version,config_json,created_at,actor) VALUES(10,?,?,?)',
                ('{}', '2026-10-26T12:00:00.000Z', 'system:bootstrap'))
        with self.as_role(self.operator):
            self.denied('UPDATE xcontrol.central_config_versions SET config_json=?', ('{}',))
            result = self.store.restore_config(version=4, expected_version=9, operation_id=operation(), now=NOW)
            self.assertEqual(result['desired_version'], 10)
            self.assertEqual(self.store.config_version(10)['value']['gemini']['style'], 'applied')
            with self.assertRaisesRegex(CentralControlError, '^config_version_not_found$'):
                self.store.config_version(8)
        self.db.execute(f'UPDATE {self.schema}.central_config_versions SET config_json=? WHERE version=10', ('{}',))
        with self.assertRaisesRegex(CentralControlError, '^central_configuration_invalid$'):
            self.store.restore_config(version=10, expected_version=10, operation_id=operation(), now=NOW)
        with self.assertRaisesRegex(self.psycopg.errors.RaiseException, 'central_configuration_invalid'):
            self.db.conn.execute(self.install, prepare=False)
        self.db.conn.execute('ROLLBACK')

    def test_concurrent_history_restore_is_cas_atomic_and_identical_restore_is_idempotent(self):
        with self.as_role(self.operator):
            self.store.set_config(value={}, expected_version=1, operation_id=operation(), now=NOW)
        def parallel(action):
            barrier = threading.Barrier(2)
            def work(index):
                db = Database(self.url)
                self.assertTrue(db.pg)
                store = Store(db)
                store.prefix = self.schema + '.'
                try:
                    db.conn.execute(self.sql.SQL('SET ROLE {}').format(self.sql.Identifier(self.operator)))
                    barrier.wait(timeout=10)
                    try:
                        return action(store, index)
                    except CentralControlError as error:
                        return error.code
                finally:
                    db.close()
            with ThreadPoolExecutor(max_workers=2) as executor:
                return list(executor.map(work, (0, 1)))
        results = parallel(lambda store, index: store.restore_config(version=1, expected_version=2,
            operation_id=operation(), actor='owner:alice', now=NOW) if index else
            store.set_config(value={}, expected_version=2, operation_id=operation(), now=NOW))
        self.assertEqual(sum(isinstance(result, dict) for result in results), 1)
        self.assertIn('revision_conflict', results)
        op = operation()
        results = parallel(lambda store, _: store.restore_config(version=1, expected_version=3,
            operation_id=op, actor='owner:alice', now=NOW))
        self.assertEqual(results[0], results[1])
        self.assertEqual([row['version'] for row in self.store.config_history()['items']], [4, 3, 2, 1])
        self.assertEqual(self.db.one(f'SELECT COUNT(*) AS n FROM {self.schema}.central_config_versions '
            'WHERE operation_id=?', (op,))['n'], 1)


if __name__ == '__main__':
    unittest.main()
