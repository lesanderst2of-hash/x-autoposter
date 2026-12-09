"""Restricted maintenance actions and isolated recovery; no live services."""

from datetime import UTC, datetime, timedelta
from contextlib import closing
import json
import os
from pathlib import Path
import socket
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import stat
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
import uuid
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from xautoposter.central_control import Store
from xautoposter.central_release import load_authority
from xautoposter.database import Database
from xautoposter.central_maintenance import (MaintenanceClient, MaintenanceError,
    MaintenanceManager, ca_certificate, ci_evidence, receive_line, trusted_postgres_path)

NOW = datetime(2026, 10, 26, 12, tzinfo=UTC)
ROOT = Path(__file__).resolve().parents[1]


def identifier():
    return str(uuid.uuid4())


@unittest.skipUnless(os.name == 'posix', 'Restricted Unix maintenance manager')
class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.state = self.root / 'state'
        self.state.mkdir(mode=0o700)
        self.database = Database(str(self.root / 'authority.sqlite'))
        self.addCleanup(self.database.close)
        self.store = Store(self.database)
        self.store.initialize_local()
        self.calls = []
        self.active = 'active'
        def runner(command, **kwargs):
            self.calls.append((command, kwargs))
            if command[1] == 'stop':
                self.active = 'inactive'
            return subprocess.CompletedProcess(command, 0,
                stdout=('ActiveState=' + self.active + '\nSubState=running\nUnitFileState=disabled\n').encode(), stderr=b'')
        self.manager = MaintenanceManager(state=self.state, backups=self.root / 'private/backups',
                                           runner=runner, sources={}, authority_loader=self.authority)

    def authority(self, key):
        with closing(Database(self.database.url)) as db:
            return load_authority(db, key)

    def request(self, kind, payload, request_id=None):
        if kind == 'receipt':
            return {'id': request_id or identifier(), 'kind': kind, 'payload': payload}
        receipt = self.store.enqueue_task(kind=kind, payload=payload, operation_id=request_id or identifier(),
            actor='owner@example.com', config_version=None, max_attempts=1, now=NOW)
        task = self.store.claim(now=NOW, lease_seconds=300)
        self.assertEqual(task['id'], receipt['task_id'])
        return {'id': task['id'], 'kind': kind, 'payload': payload}

    def private_tools(self, version='17.11'):
        prefix = self.root / 'private-pg17'
        for relative in ('bin', 'usr/lib/postgresql/17/bin', 'usr/lib/x86_64-linux-gnu'):
            (prefix / relative).mkdir(parents=True, exist_ok=True)
        versions = {}
        for name in ('pg_dump', 'pg_restore'):
            versions[name] = name + ' (PostgreSQL) ' + version
            # These fixtures really answer --version; the action runner never
            # supplies their health/version result.
            for relative in ('bin', 'usr/lib/postgresql/17/bin'):
                path = prefix / relative / name
                path.write_text('#!/bin/sh\nprintf \'%s\\n\' \'' + versions[name] + '\'\n')
                path.chmod(0o755)
        (prefix / 'tools-receipt.json').write_text(json.dumps({'state': 'verified',
            'signature_verified': True, 'fingerprint': 'B97B0AFCAA1A47F044F244A07FCC7D46ACCC4CF8',
            'global_packages_changed': False, 'versions': versions}))
        return prefix

    def test_service_allowlist_reads_actual_state_and_persists_idempotent_receipt(self):
        request = self.request('service_action', {'module': 'central_worker', 'action': 'stop'})
        result = self.manager.handle(request, NOW)
        self.assertEqual(result['status'], 'succeeded')
        self.assertTrue(result['result']['applied'])
        self.assertEqual(result['result']['observed']['ActiveState'], 'inactive')
        self.assertFalse(result['result']['remote_queue_cancelled'])
        self.assertEqual(self.manager.handle(request, NOW), result)
        self.assertEqual(len(self.calls), 2)
        other = self.manager.handle(self.request('receipt', {'request_id': request['id']}), NOW)
        self.assertEqual(other['result']['status'], 'succeeded')
        self.assertTrue(all('shell' not in kwargs for _, kwargs in self.calls))

    def test_shell_unknown_service_legacy_restart_and_arbitrary_path_are_unavailable(self):
        for payload in ({'module': 'central_worker', 'action': 'stop; rm -rf /'},
                        {'module': 'anything.service', 'action': 'stop'},
                        {'module': 'scheduler', 'action': 'start'},
                        {'module': 'scheduler', 'action': 'restart'},
                        {'module': 'central_worker', 'action': 'stop', 'path': '/tmp/anything'}):
            with self.assertRaises(MaintenanceError):
                self.manager.service_action(payload)
        self.assertEqual(self.calls, [])

    def test_local_worker_uid_without_immutable_owner_proof_cannot_control_services(self):
        request = {'id': identifier(), 'kind': 'service_action',
                   'payload': {'module': 'central_worker', 'action': 'stop'}}
        with self.assertRaises(MaintenanceError):
            self.manager.handle(request, NOW)
        self.assertEqual(self.calls, [])
        self.assertEqual(list(self.manager.receipts.iterdir()), [])

    def test_changed_socket_payload_and_planner_actor_cannot_reuse_owner_proof(self):
        request = self.request('service_action', {'module': 'central_worker', 'action': 'stop'})
        with self.assertRaises(MaintenanceError):
            self.manager.handle(request | {'payload': {'module': 'publisher', 'action': 'restart'}}, NOW)
        self.database.execute("UPDATE central_tasks SET actor='system:planner' WHERE id=?", (request['id'],))
        with self.assertRaises(MaintenanceError):
            self.manager.handle(request, NOW)
        self.assertEqual(self.calls, [])

    def test_durable_uncertain_intent_is_not_reexecuted_after_restart(self):
        request = self.request('service_action', {'module': 'central_worker', 'action': 'restart'})
        def crash(*args, **kwargs):
            raise KeyboardInterrupt()
        self.manager.runner = crash
        with self.assertRaises(KeyboardInterrupt):
            self.manager.handle(request, NOW)
        self.manager.runner = lambda *args, **kwargs: self.fail('Uncertain request must not be replayed')
        self.assertEqual(self.manager.handle(request, NOW)['status'], 'uncertain')
        with self.assertRaises(MaintenanceError):
            self.manager.handle(request | {'payload': {'module': 'central_worker', 'action': 'stop'}}, NOW)

    def test_long_backup_does_not_block_service_control_and_duplicate_receipt_does_not_replay(self):
        entered, release = threading.Event(), threading.Event()
        original = self.manager.backup
        def slow_backup(payload, now):
            entered.set()
            release.wait(timeout=2)
            return {'backup_id': identifier(), 'complete': False}
        self.manager.backup = slow_backup
        request = self.request('backup', {})
        responses = []
        thread = threading.Thread(target=lambda: responses.append(self.manager.handle(request, NOW)))
        thread.start()
        self.assertTrue(entered.wait(timeout=1))
        duplicate = self.manager.handle(request, NOW)
        self.assertEqual(duplicate['status'], 'uncertain')
        stop = self.manager.handle(self.request('service_action', {'module': 'central_worker', 'action': 'stop'}), NOW)
        self.assertTrue(stop['result']['applied'])
        self.assertTrue(thread.is_alive())
        release.set()
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(responses[0]['status'], 'succeeded')
        self.manager.backup = original

    def test_stale_buffered_command_is_rejected_before_service_execution(self):
        request = self.request('service_action', {'module': 'central_worker', 'action': 'start'})
        request['at'] = (NOW - timedelta(seconds=61)).isoformat()
        result = self.manager.handle(request, NOW)
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['error_code'], 'lease_lost')
        self.assertEqual(self.calls, [])

    def test_readback_disagreement_is_visible_not_reported_applied(self):
        self.manager.runner = lambda command, **kwargs: subprocess.CompletedProcess(command, 0,
            stdout=b'ActiveState=failed\nSubState=failed\n', stderr=b'')
        response = self.manager.handle(self.request('service_action', {'module': 'central_worker', 'action': 'start'}), NOW)
        self.assertEqual(response['status'], 'succeeded')
        self.assertFalse(response['result']['applied'])
        self.assertEqual(response['result']['observed']['ActiveState'], 'failed')

    def test_consistent_sqlite_backup_and_actual_isolated_restore_keep_production_unchanged(self):
        source = self.state / 'history.sqlite'
        with closing(sqlite3.connect(source)) as database, database:
            database.execute('CREATE TABLE draft(body TEXT)')
            database.execute("INSERT INTO draft VALUES('私有草稿')")
        config = self.state / 'settings.json'
        config.write_text('{"enabled":false}')
        self.manager.sources = {'history.sqlite': source, 'settings.json': config}
        receipt = self.manager.handle(self.request('backup', {}), NOW)
        result = receipt['result']
        self.assertTrue(result['complete'])
        self.assertFalse(result['restore_verified'])
        with closing(sqlite3.connect(source)) as database, database:
            database.execute("UPDATE draft SET body='当前版本'")
        verification = self.manager.handle(self.request('verify_backup', {'backup_id': result['backup_id']}), NOW)
        self.assertTrue(verification['result']['restore_verified'])
        self.assertEqual(verification['result']['isolated_sqlite_restores'], 1)
        self.assertFalse(verification['result']['production_modified'])
        with closing(sqlite3.connect(source)) as database, database:
            self.assertEqual(database.execute('SELECT body FROM draft').fetchone()[0], '当前版本')
        archive = self.manager.backups / result['backup_id']
        self.assertEqual((archive / 'history.sqlite').stat().st_mode & 0o777, 0o600)
        self.assertEqual(archive.stat().st_mode & 0o777, 0o700)
        self.assertEqual(list(self.manager.backups.glob('.restore-check-*')), [])

    def test_tampered_backup_and_manifest_traversal_fail_closed(self):
        source = self.state / 'settings.json'
        source.write_text('{}')
        self.manager.sources = {'settings.json': source}
        result = self.manager.handle(self.request('backup', {}), NOW)['result']
        self.assertFalse(result['complete'])
        folder = self.manager.backups / result['backup_id']
        (folder / 'settings.json').write_text('{"tampered":true}')
        verify = self.manager.handle(self.request('verify_backup', {'backup_id': result['backup_id']}), NOW)
        self.assertEqual(verify['status'], 'failed')
        manifest = json.loads((folder / 'manifest.json').read_text())
        manifest['files'][0]['path'] = '../../outside'
        (folder / 'manifest.json').write_text(json.dumps(manifest))
        verify = self.manager.handle(self.request('verify_backup', {'backup_id': result['backup_id']}), NOW)
        self.assertEqual(verify['status'], 'failed')

    def test_backup_rejects_source_symlinks_and_cleans_staging(self):
        source = self.state / 'settings.json'
        source.write_text('{}')
        alias = self.state / 'alias.json'
        alias.symlink_to(source)
        self.manager.sources = {'alias.json': alias}
        self.assertEqual(self.manager.handle(self.request('backup', {}), NOW)['status'], 'failed')
        self.assertEqual(list(self.manager.backups.glob('.pending-*')), [])

    def test_provider_credentials_never_enter_command_arguments_receipts_or_archive(self):
        self.manager.database_url = 'postgresql://private_user:super_secret@db.invalid/private_db'
        def dump_runner(command, **kwargs):
            self.calls.append((command, kwargs))
            if command[0] == 'pg_dump':
                Path(next(value.removeprefix('--file=') for value in command if value.startswith('--file='))).write_bytes(b'PGDMPfixture')
            return subprocess.CompletedProcess(command, 0, stdout=b'', stderr=b'')
        self.manager.runner = dump_runner
        result = self.manager.handle(self.request('backup', {}), NOW)
        self.assertEqual(result['status'], 'succeeded')
        self.assertNotIn('super_secret', json.dumps(result))
        self.assertNotIn('super_secret', json.dumps(self.calls))
        folder = self.manager.backups / result['result']['backup_id']
        self.assertFalse((folder / '.pg-service').exists())
        verification = self.manager.handle(self.request('verify_backup', {'backup_id': result['result']['backup_id']}), NOW)
        self.assertTrue(verification['result']['postgres_archive_readable'])
        self.assertFalse(verification['result']['postgres_restore_verified'])
        self.assertFalse(verification['result']['restore_verified'])

    def test_dump_service_retains_validated_ca_and_tls_without_secret_arguments(self):
        for ca in ('system', '/usr/local/share/ca-certificates/supabase.crt'):
            with self.subTest(ca=ca):
                query = urlencode({'sslmode': 'verify-full', 'sslrootcert': ca})
                self.manager.database_url = 'postgresql://backup:private-secret@db.invalid/postgres?' + query
                output = self.root / 'database.dump'
                def runner(command, **kwargs):
                    service = Path(kwargs['env']['PGSERVICEFILE'])
                    content = service.read_text()
                    self.assertIn('sslmode=verify-full\n', content)
                    self.assertIn('sslrootcert=' + ca + '\n', content)
                    self.assertEqual(stat.S_IMODE(service.stat().st_mode), 0o600)
                    self.assertNotIn('private-secret', json.dumps(command))
                    output.write_bytes(b'PGDMPfixture')
                    return subprocess.CompletedProcess(command, 0, stdout=b'', stderr=b'')
                self.manager.runner = runner
                with patch('xautoposter.central_maintenance.ca_certificate', return_value=ca) as validate:
                    self.manager._postgres_dump(output)
                validate.assert_called_once_with(ca)
                self.assertFalse((self.root / '.pg-service').exists())

    def test_restore_admin_and_pgservice_keep_the_same_validated_ca(self):
        import psycopg
        for ca in ('system', '/usr/local/share/ca-certificates/supabase.crt'):
            with self.subTest(ca=ca):
                query = urlencode({'sslmode': 'verify-full', 'sslrootcert': ca})
                url = 'postgresql://restore:private-secret@localhost/xautoposter_test?' + query
                self.manager.verify_database_url = url
                admin, restored = MagicMock(), MagicMock()
                admin.__enter__.return_value = admin
                restored.__enter__.return_value = restored
                restored.execute.side_effect = [SimpleNamespace(fetchone=lambda: (1,)),
                    SimpleNamespace(fetchone=lambda: (None,)), SimpleNamespace(fetchone=lambda: (None,))]
                def runner(command, **kwargs):
                    content = Path(kwargs['env']['PGSERVICEFILE']).read_text()
                    self.assertIn('sslmode=verify-full\n', content)
                    self.assertIn('sslrootcert=' + ca + '\n', content)
                    self.assertNotIn('private-secret', json.dumps(command))
                    return subprocess.CompletedProcess(command, 0, stdout=b'', stderr=b'')
                self.manager.runner = runner
                with patch('xautoposter.central_maintenance.ca_certificate', return_value=ca), \
                        patch.object(psycopg, 'connect', side_effect=[admin, restored]) as connect:
                    self.assertTrue(self.manager._isolated_postgres_restore(self.root / 'fixture.dump', self.root))
                self.assertEqual(connect.call_args_list[0].args, (url,))
                self.assertEqual(connect.call_args_list[1].kwargs['sslrootcert'], ca)
                self.assertEqual(connect.call_args_list[1].kwargs['sslmode'], 'verify-full')
                self.assertFalse((self.root / '.verify-service').exists())

    def test_invalid_tls_or_options_fail_before_connecting_or_invoking_pg_tools(self):
        import psycopg
        queries = ('sslmode=verify-full&sslrootcert=system&sslrootcert=system',
            'sslmode=verify-full&sslmode=require', 'sslmode=require&sslrootcert=system',
            'sslmode=verify-full&sslrootcert=relative.crt', 'sslmode=verify-full&sslrootcert=',
            'sslmode=verify-full&sslrootcert=%2Fetc%2F..%2Ftmp%2Fprivate-secret.crt',
            'sslmode=verify-full&options=private-secret', 'sslmode=verify-full&role=private-secret')
        for query in queries:
            with self.subTest(query=query):
                url = 'postgresql://u:private-secret@localhost/xautoposter_test?' + query
                self.manager.database_url = self.manager.verify_database_url = url
                with patch.object(psycopg, 'connect') as connect:
                    for operation in (lambda: self.manager._postgres_dump(self.root / 'fixture.dump'),
                            lambda: self.manager._isolated_postgres_restore(self.root / 'fixture.dump', self.root)):
                        with self.assertRaisesRegex(MaintenanceError, '^capability_unavailable$'):
                            operation()
                    connect.assert_not_called()
                self.assertEqual(self.calls, [])
                self.assertFalse((self.root / '.pg-service').exists())
                self.assertFalse((self.root / '.verify-service').exists())

    def test_ca_file_and_ancestors_reject_nonroot_write_symlinks_and_directories(self):
        ca = '/etc/ssl/certs/supabase.crt'
        path, parent = MagicMock(), MagicMock()
        path.__str__.return_value = ca
        path.is_absolute.return_value = True
        path.parts = ('/', 'etc', 'ssl', 'certs', 'supabase.crt')
        path.parents = (parent,)
        path.lstat.return_value = SimpleNamespace(st_uid=0, st_mode=stat.S_IFREG | 0o644)
        parent.lstat.return_value = SimpleNamespace(st_uid=0, st_mode=stat.S_IFDIR | 0o755)
        with patch('xautoposter.central_maintenance.Path', return_value=path):
            self.assertEqual(ca_certificate(ca), ca)
            for entry in (path, parent):
                safe = entry.lstat.return_value
                for unsafe in (SimpleNamespace(st_uid=1001, st_mode=safe.st_mode),
                        SimpleNamespace(st_uid=0, st_mode=safe.st_mode | 0o022),
                        SimpleNamespace(st_uid=0, st_mode=stat.S_IFLNK | 0o777)):
                    entry.lstat.return_value = unsafe
                    with self.assertRaisesRegex(MaintenanceError, '^capability_unavailable$'):
                        ca_certificate(ca)
                entry.lstat.return_value = safe
            path.lstat.return_value = SimpleNamespace(st_uid=0, st_mode=stat.S_IFDIR | 0o755)
            with self.assertRaisesRegex(MaintenanceError, '^capability_unavailable$'):
                ca_certificate(ca)

    def test_postgres_restore_rejects_remote_or_non_test_admin_targets_before_connecting(self):
        for url in ('postgresql://u:p@db.example.com/postgres', 'postgresql://u:p@localhost/production'):
            self.manager.verify_database_url = url
            with self.assertRaisesRegex(MaintenanceError, '^capability_unavailable$'):
                self.manager._isolated_postgres_restore(self.root / 'archive.dump', self.root)

    def test_fixed_private_tools_are_used_for_dump_list_and_actual_restore(self):
        import psycopg
        prefix = self.private_tools()
        self.manager.database_url = 'postgresql://backup:private-secret@db.invalid/postgres'
        self.manager.verify_database_url = 'postgresql://restore:private-secret@localhost/xautoposter_test'
        def runner(command, **kwargs):
            self.calls.append((command, kwargs))
            if Path(command[0]).name == 'pg_dump':
                Path(next(value.removeprefix('--file=') for value in command if value.startswith('--file='))).write_bytes(b'PGDMPfixture')
            self.assertNotIn('--version', command)
            self.assertNotIn('private-secret', json.dumps(command))
            return subprocess.CompletedProcess(command, 0, stdout=b'', stderr=b'')
        self.manager.runner = runner
        admin, restored = MagicMock(), MagicMock()
        admin.__enter__.return_value = admin
        restored.__enter__.return_value = restored
        restored.execute.side_effect = [SimpleNamespace(fetchone=lambda: (1,)),
            SimpleNamespace(fetchone=lambda: (None,)), SimpleNamespace(fetchone=lambda: (None,))]
        # Host root ownership is covered separately. All three version probes
        # still execute actual fixture programs instead of action-runner mocks.
        with patch('xautoposter.central_maintenance.PG17_PREFIX', prefix), \
                patch('xautoposter.central_maintenance.trusted_postgres_path'), \
                patch.object(psycopg, 'connect', side_effect=[admin, restored]):
            backup = self.manager.backup({}, NOW)
            result = self.manager.verify_backup({'backup_id': backup['backup_id']})
        self.assertTrue(result['postgres_restore_verified'])
        self.assertEqual([command[0] for command, _ in self.calls],
            [str(prefix / 'bin/pg_dump'), str(prefix / 'bin/pg_restore'), str(prefix / 'bin/pg_restore')])
        self.assertIn('--list', self.calls[1][0])
        self.assertIn('--exit-on-error', self.calls[2][0])

    def test_present_private_tools_never_fall_back_on_bad_version_receipt_or_executable(self):
        prefix = self.private_tools(version='14.20')
        self.manager.database_url = 'postgresql://backup:private-secret@db.invalid/postgres'
        with patch('xautoposter.central_maintenance.PG17_PREFIX', prefix), \
                patch('xautoposter.central_maintenance.trusted_postgres_path'):
            with self.assertRaisesRegex(MaintenanceError, '^capability_unavailable$'):
                self.manager._postgres_dump(self.root / 'fixture.dump')
        self.assertEqual(self.calls, [])
        self.assertFalse((self.root / '.pg-service').exists())
        self.assertFalse((self.root / 'fixture.dump').exists())
        # A real PG17 version cannot replace the installed signature receipt.
        tool = prefix / 'bin/pg_dump'
        tool.write_text('#!/bin/sh\nprintf \'pg_dump (PostgreSQL) 17.11\\n\'\n')
        receipt = prefix / 'tools-receipt.json'
        proof = json.loads(receipt.read_text())
        proof['versions']['pg_dump'] = 'pg_dump (PostgreSQL) 17.11'
        for changed in (proof | {'signature_verified': False}, proof | {'fingerprint': '0' * 40},
                        proof | {'versions': []}, proof | {'versions': proof['versions'] | {'pg_dump': 'pg_dump (PostgreSQL) 17.12'}}):
            receipt.write_text(json.dumps(changed))
            with patch('xautoposter.central_maintenance.PG17_PREFIX', prefix), \
                    patch('xautoposter.central_maintenance.trusted_postgres_path'):
                with self.assertRaisesRegex(MaintenanceError, '^capability_unavailable$'):
                    self.manager._postgres_tool('pg_dump')
        receipt.write_text(json.dumps(proof))
        tool.chmod(0o644)
        with patch('xautoposter.central_maintenance.PG17_PREFIX', prefix), \
                patch('xautoposter.central_maintenance.trusted_postgres_path'):
            with self.assertRaisesRegex(MaintenanceError, '^capability_unavailable$'):
                self.manager._postgres_tool('pg_dump')

    def test_untrusted_private_tools_cannot_use_action_runner_health_or_fallback(self):
        prefix = self.private_tools(version='14.20')
        self.manager.runner = lambda *_args, **_kwargs: self.fail('An action runner cannot pass tool health checks')
        with patch('xautoposter.central_maintenance.PG17_PREFIX', prefix), \
                patch('xautoposter.central_maintenance.trusted_postgres_path',
                      side_effect=MaintenanceError('capability_unavailable')):
            with self.assertRaisesRegex(MaintenanceError, '^capability_unavailable$'):
                self.manager._postgres_tool('pg_dump')
        with patch('xautoposter.central_maintenance.PG17_PREFIX', prefix), \
                patch('xautoposter.central_maintenance.trusted_postgres_path'):
            with self.assertRaisesRegex(MaintenanceError, '^capability_unavailable$'):
                self.manager._postgres_tool('pg_dump')
        with patch('xautoposter.central_maintenance.PG17_PREFIX', self.root / 'absent-pg17'):
            self.assertEqual(self.manager._postgres_tool('pg_dump'), 'pg_dump')
            self.assertEqual(self.manager._postgres_tool('pg_restore'), 'pg_restore')
        alias = self.root / 'broken-private-pg17'
        alias.symlink_to(self.root / 'missing-tool-prefix')
        with patch('xautoposter.central_maintenance.PG17_PREFIX', alias):
            with self.assertRaisesRegex(MaintenanceError, '^capability_unavailable$'):
                self.manager._postgres_tool('pg_dump')

    def test_private_tool_paths_require_root_regular_files_and_safe_ancestors(self):
        path, parent = MagicMock(), MagicMock()
        path.parents = (parent,)
        path.lstat.return_value = SimpleNamespace(st_uid=0, st_mode=stat.S_IFREG | 0o755)
        parent.lstat.return_value = SimpleNamespace(st_uid=0, st_mode=stat.S_IFDIR | 0o755)
        trusted_postgres_path(path)
        for entry in (path, parent):
            safe = entry.lstat.return_value
            for unsafe in (SimpleNamespace(st_uid=997, st_mode=safe.st_mode),
                    SimpleNamespace(st_uid=0, st_mode=safe.st_mode | 0o022),
                    SimpleNamespace(st_uid=0, st_mode=stat.S_IFLNK | 0o777)):
                entry.lstat.return_value = unsafe
                with self.assertRaisesRegex(MaintenanceError, '^capability_unavailable$'):
                    trusted_postgres_path(path)
            entry.lstat.return_value = safe
        with self.assertRaisesRegex(MaintenanceError, '^capability_unavailable$'):
            trusted_postgres_path(path, directory=True)

    def test_missing_socket_and_missing_backup_report_unavailable(self):
        with self.assertRaisesRegex(MaintenanceError, '^capability_unavailable$'):
            MaintenanceClient('/nonexistent/control.sock').execute('backup', {}, NOW)
        result = self.manager.handle(self.request('verify_backup', {'backup_id': identifier()}), NOW)
        self.assertEqual(result['status'], 'failed')

    def test_untrusted_service_stdout_is_not_returned(self):
        self.manager.runner = lambda command, **kwargs: subprocess.CompletedProcess(command, 0,
            stdout=b'ActiveState=active\nCredential=super_secret\nSubState=Bearer abc\n', stderr=b'secret')
        result = self.manager.handle(self.request('service_action', {'module': 'central_worker', 'action': 'status'}), NOW)
        self.assertNotIn('super_secret', json.dumps(result))
        self.assertNotIn('Bearer', json.dumps(result))

    def test_ci_requires_candidate_exact_sha_success_and_real_validation_steps(self):
        sha = 'a' * 40
        job = {'name': 'linux', 'head_sha': sha, 'status': 'completed', 'conclusion': 'success',
               'steps': [{'name': 'Run tests', 'status': 'completed', 'conclusion': 'success'}]}
        self.assertFalse(ci_evidence(sha, [job], ['linux'])['deployed'])
        for changed in (job | {'steps': []}, job | {'head_sha': 'b' * 40}, job | {'conclusion': 'cancelled'},
                        job | {'steps': [{'name': 'Set up job', 'status': 'completed', 'conclusion': 'success'}]}):
            with self.assertRaises(MaintenanceError):
                ci_evidence(sha, [changed], ['linux'])

    def test_service_units_separate_privilege_and_do_not_auto_enable_jobs(self):
        worker = (ROOT / 'deploy/x-central-worker.service').read_text()
        manager = (ROOT / 'deploy/x-central-manager.service').read_text()
        self.assertIn('User=xautoposter', worker)
        self.assertIn('EnvironmentFile=/etc/xautoposter/central-runtime.env', worker)
        self.assertNotIn('EnvironmentFile=/etc/xautoposter/runtime.env', worker)
        self.assertIn('User=root', manager)
        self.assertIn('WorkingDirectory=/var/lib/x-central-manager', manager)
        self.assertIn('python -P -m xautoposter.central_maintenance', manager)
        self.assertIn('PYTHONSAFEPATH=1', manager)
        self.assertIn('NoNewPrivileges=true', worker)
        self.assertNotIn('CENTRAL_JOBS_ENABLED=true', worker)
        self.assertNotIn('CENTRAL_CONTROL_ENABLED=true', worker)
        self.assertIn('manager.env', manager)
        self.assertNotIn('runtime.env', manager)
        self.assertNotIn('/usr/bin/sudo', worker)


@unittest.skipUnless(os.name == 'posix' and hasattr(socket, 'AF_UNIX'), 'Unix socket integration')
class MaintenanceSocketTests(unittest.TestCase):
    def test_private_client_receipt_roundtrip_and_bounded_protocol(self):
        with tempfile.TemporaryDirectory(dir=os.path.realpath('/tmp')) as folder:
            path = str(Path(folder).resolve() / 'control.sock')
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listener.bind(path)
            listener.listen(1)
            def server():
                with listener:
                    connection, _ = listener.accept()
                    with connection:
                        request = json.loads(receive_line(connection))
                        connection.sendall(json.dumps({'id': request['id'], 'status': 'succeeded',
                                                       'result': {'integrity_verified': True}}).encode() + b'\n')
            thread = threading.Thread(target=server)
            thread.start()
            result = MaintenanceClient(path).execute('backup', {}, NOW, request_id=identifier())
            thread.join(timeout=2)
            self.assertFalse(thread.is_alive())
            self.assertTrue(result['integrity_verified'])


@unittest.skipUnless(os.name == 'posix' and os.environ.get('TEST_DATABASE_URL')
    and shutil.which('pg_dump') and shutil.which('pg_restore'),
    'Needs disposable loopback PostgreSQL and matching PostgreSQL CLI tools')
class MaintenancePostgresTests(unittest.TestCase):
    def test_actual_custom_archive_restores_into_fresh_loopback_database_and_is_removed(self):
        import psycopg
        from xautoposter.database import Database
        parsed = urlsplit(os.environ['TEST_DATABASE_URL'])
        if parsed.hostname not in ('127.0.0.1', 'localhost') or 'test' not in parsed.path:
            self.fail('Disposable loopback test target required')
        query = parse_qs(parsed.query)
        query['sslmode'] = ['disable']
        url = urlunsplit(parsed._replace(query=urlencode(query, doseq=True)))
        source = Database(url, initialize=True)
        self.addCleanup(source.close)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            manager = MaintenanceManager(state=root, backups=root / 'private/backups',
                sources={}, database_url=url, verify_database_url=url)
            backup = manager.backup({}, NOW)
            self.assertEqual(backup['database'], 'postgres_dump')
            result = manager.verify_backup({'backup_id': backup['backup_id']})
            self.assertTrue(result['postgres_restore_verified'])
            self.assertTrue(result['restore_verified'])
            self.assertEqual(result['verification_scope'], 'isolated_postgres_database')
            with psycopg.connect(url, autocommit=True) as database:
                self.assertEqual(database.execute("SELECT count(*) FROM pg_database WHERE datname LIKE 'xcentral_verify_%'").fetchone()[0], 0)



if __name__ == '__main__':
    unittest.main()
