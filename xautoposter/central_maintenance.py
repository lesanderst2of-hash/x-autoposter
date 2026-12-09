"""Restricted, separately privileged local maintenance broker.

The content worker is never root. Requests use a permissioned Unix socket and a
fixed command list. Receipts survive worker shutdown; timeouts never authorize
an automatic replay of an uncertain maintenance action.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import socket
import sqlite3
import stat
import struct
import subprocess
import tempfile
import threading
from urllib.parse import parse_qs, unquote, urlsplit
import uuid

from .central_control import CentralControlError, identity, iso
from .security import local_file_lock
from .util import parse_date

MAX_REQUEST = 16384
SERVICES = {'central_worker': 'x-central-worker.service', 'publisher': 'x-central-publisher.service',
            'scheduler': 'x-autoposter.timer'}
ACTIONS = frozenset({'service_action', 'backup', 'verify_backup', 'receipt', 'capabilities', 'credential_change',
                     'release_preflight', 'deploy_release', 'rollback_release', 'postbox_cleanup'})
OWNER_ACTIONS = ACTIONS - {'receipt', 'capabilities', 'credential_change', 'postbox_cleanup'}
PG17_PREFIX = Path('/usr/local/lib/x-central-pg17')
PGDG_FINGERPRINT = 'B97B0AFCAA1A47F044F244A07FCC7D46ACCC4CF8'


class MaintenanceError(CentralControlError):
    pass


def private_directory(path):
    path = Path(path)
    if path.is_symlink() or any(parent.is_symlink() for parent in path.parents):
        raise MaintenanceError('capability_unavailable')
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not path.is_dir() or path.stat().st_uid != os.geteuid() or path.stat().st_mode & 0o027:
        raise MaintenanceError('capability_unavailable')
    return path


def atomic_json(path, value):
    descriptor, temporary = tempfile.mkstemp(prefix='.receipt-', dir=path.parent)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, 'w') as handle:
            json.dump(value, handle, ensure_ascii=False, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if Path(temporary).exists():
            Path(temporary).unlink()


def digest(path):
    result = hashlib.sha256()
    with path.open('rb') as source:
        while block := source.read(1024 * 1024):
            result.update(block)
    return result.hexdigest()


def ca_certificate(value):
    """Only a CA named by root's private configuration may reach libpq."""
    if value == 'system':
        return value
    if (not isinstance(value, str) or value != value.strip()
            or any(character in value for character in ('\n', '\r', '\x00', '\\', '#', '='))):
        raise MaintenanceError('capability_unavailable')
    path = Path(value)
    if not path.is_absolute() or str(path) != value or '..' in path.parts:
        raise MaintenanceError('capability_unavailable')
    try:
        for entry in (path, *path.parents):
            info = entry.lstat()
            if (stat.S_ISLNK(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022
                    or (entry == path and not stat.S_ISREG(info.st_mode))):
                raise MaintenanceError('capability_unavailable')
    except OSError:
        raise MaintenanceError('capability_unavailable') from None
    return value


def postgres_service_parameters(url, *, default_sslmode='require'):
    """Preserve reviewed TLS settings, without forwarding arbitrary libpq options."""
    try:
        parsed = urlsplit(url)
        options = parse_qs(parsed.query, keep_blank_values=True)
        if (parsed.scheme not in ('postgres', 'postgresql') or not parsed.hostname or parsed.fragment
                or set(options) - {'sslmode', 'sslrootcert', 'connect_timeout'}
                or any(len(values) != 1 for values in options.values())):
            raise ValueError
        values = {'host': parsed.hostname, 'port': str(parsed.port or 5432),
                  'user': unquote(parsed.username or ''), 'password': unquote(parsed.password or ''),
                  'dbname': unquote(parsed.path.removeprefix('/'))}
        mode = options.get('sslmode', [default_sslmode])[0]
        loopback = parsed.hostname in ('127.0.0.1', 'localhost', '::1')
        if mode is not None:
            if mode not in ('require', 'verify-ca', 'verify-full') and not (mode == 'disable' and loopback):
                raise ValueError
            values['sslmode'] = mode
        if 'sslrootcert' in options:
            values['sslrootcert'] = ca_certificate(options['sslrootcert'][0])
            if values['sslrootcert'] == 'system' and mode not in (None, 'verify-full'):
                raise ValueError
        if 'connect_timeout' in options:
            timeout = options['connect_timeout'][0]
            if not timeout.isascii() or not timeout.isdigit() or not 1 <= int(timeout) <= 300:
                raise ValueError
            values['connect_timeout'] = timeout
        if any(value != value.strip() or any(character in value for character in ('\n', '\r', '\x00'))
               for value in values.values()):
            raise ValueError
        return values
    except (OSError, TypeError, ValueError):
        raise MaintenanceError('capability_unavailable') from None


def trusted_postgres_path(path, *, directory=False):
    for entry in (path, *path.parents):
        info = entry.lstat()
        if (info.st_uid != 0 or info.st_mode & 0o022 or stat.S_ISLNK(info.st_mode)
                or entry == path and not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))):
            raise MaintenanceError('capability_unavailable')


def ci_evidence(candidate_sha, jobs, required_jobs):
    """A completed green run with zero steps is not deployable evidence."""
    if (not isinstance(candidate_sha, str) or len(candidate_sha) != 40
            or any(character not in '0123456789abcdef' for character in candidate_sha)
            or not required_jobs or not isinstance(jobs, list)):
        raise MaintenanceError('capability_unavailable')
    indexed = {job.get('name'): job for job in jobs if isinstance(job, dict)}
    for name in required_jobs:
        job = indexed.get(name)
        if (not job or job.get('head_sha') != candidate_sha or job.get('status') != 'completed'
                or job.get('conclusion') != 'success' or not job.get('steps')
                or not any(step.get('conclusion') == 'success' and step.get('status') == 'completed'
                           and re.search(r'test|lint|validat|build|check|suite|manifest|offline',
                                         str(step.get('name', '')), re.I)
                           for step in job['steps'])
                or any(step.get('conclusion') in ('failure', 'cancelled', 'timed_out') for step in job['steps'])):
            raise MaintenanceError('capability_unavailable')
    return {'candidate_sha': candidate_sha, 'required_jobs': list(required_jobs),
            'ci_verified': True, 'deployed': False}


class MaintenanceClient:
    def __init__(self, socket_path=None, timeout=25):
        self.socket_path = socket_path or os.environ.get('CENTRAL_MANAGER_SOCKET')
        self.timeout = timeout

    def execute(self, kind, payload, now, request_id=None):
        if not self.socket_path or kind not in ACTIONS:
            raise MaintenanceError('capability_unavailable')
        request_id = identity(request_id or str(uuid.uuid4()))
        request = json.dumps({'id': request_id, 'kind': kind, 'payload': payload, 'at': iso(now)},
                             separators=(',', ':')).encode() + b'\n'
        if len(request) > MAX_REQUEST:
            raise MaintenanceError('invalid_task_payload')
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(900 if kind in ('deploy_release', 'rollback_release') else 60 if kind=='postbox_cleanup' else self.timeout)
                connection.connect(self.socket_path)
                connection.sendall(request)
                response = receive_line(connection)
            value = json.loads(response)
            if value.get('id') != request_id or value.get('status') not in ('succeeded', 'failed', 'uncertain'):
                raise ValueError
            if value['status'] != 'succeeded':
                raise MaintenanceError(value.get('error_code', 'capability_unavailable'))
            return value['result']
        except MaintenanceError:
            raise
        except (TimeoutError, socket.timeout):
            raise MaintenanceError('external_result_unknown') from None
        except (OSError, ValueError, KeyError, TypeError):
            raise MaintenanceError('capability_unavailable') from None

    def inspect(self, now):
        return MaintenanceClient(self.socket_path, timeout=2).execute('capabilities', {}, now)


def receive_line(connection):
    chunks, length = [], 0
    while length <= MAX_REQUEST:
        block = connection.recv(min(4096, MAX_REQUEST + 1 - length))
        if not block:
            break
        chunks.append(block)
        length += len(block)
        if b'\n' in block:
            break
    raw = b''.join(chunks)
    if length > MAX_REQUEST or not raw.endswith(b'\n') or raw.count(b'\n') != 1:
        raise MaintenanceError('invalid_task_payload')
    return raw[:-1]


class MaintenanceManager:
    def __init__(self, *, state, backups, runner=subprocess.run, database_url=None, sources=None,
                 verify_database_url=None, authority_loader=None, credentials=None, releases=None,
                 clock=None, postbox_cleanup=None):
        self.state = Path(state)
        self.backups = private_directory(backups)
        self.receipts = private_directory(self.backups.parent / 'receipts')
        self.runner = runner
        self.database_url = database_url
        self.verify_database_url = verify_database_url
        self.authority_loader, self.credentials, self.releases = authority_loader, credentials, releases
        self.clock = clock
        self.postbox_cleanup = postbox_cleanup
        # Source paths are administrator configuration, never request parameters.
        self.sources = sources if sources is not None else {
            'settings.json': self.state / 'config/settings.json',
            'central.json': self.state / 'config/central.json',
            'media': self.state / 'media',
        }

    def _postgres_tool(self, name):
        """Use the fixed administrator-installed PG17 tools, without a PATH override."""
        if name not in ('pg_dump', 'pg_restore'):
            raise MaintenanceError('capability_unavailable')
        if not PG17_PREFIX.exists() and not PG17_PREFIX.is_symlink():
            # Preserve existing development/native-PG CI installations. A
            # present but invalid private installation never falls back.
            return name
        try:
            trusted_postgres_path(PG17_PREFIX, directory=True)
            receipt = PG17_PREFIX / 'tools-receipt.json'
            trusted_postgres_path(receipt)
            if receipt.stat().st_size > 100_000:
                raise ValueError
            proof = json.loads(receipt.read_text())
            if (not isinstance(proof, dict) or not isinstance(proof.get('versions'), dict)
                    or proof.get('state') != 'verified' or proof.get('signature_verified') is not True
                    or proof.get('fingerprint') != PGDG_FINGERPRINT
                    or proof.get('global_packages_changed') is not False):
                raise ValueError
            tool = PG17_PREFIX / 'bin' / name
            binary = PG17_PREFIX / 'usr/lib/postgresql/17/bin' / name
            trusted_postgres_path(tool)
            trusted_postgres_path(binary)
            trusted_postgres_path(PG17_PREFIX / 'usr/lib/x86_64-linux-gnu', directory=True)
            if not os.access(tool, os.X_OK) or not os.access(binary, os.X_OK):
                raise ValueError
            # Health cannot be supplied by an action-runner fixture or payload.
            # The fixed wrapper supplies its private libpq path; no root env or
            # connection credential enters this non-network version probe.
            result = subprocess.run([str(tool), '--version'], env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'},
                capture_output=True, text=True, timeout=10, check=False)
            version = result.stdout.strip()
            if (result.returncode or len(version) > 4096
                    or not re.match(re.escape(name) + r' \(PostgreSQL\) 17\.[0-9]+\b', version)
                    or proof.get('versions', {}).get(name) != version):
                raise ValueError
            return str(tool)
        except (OSError, TypeError, ValueError, subprocess.SubprocessError):
            raise MaintenanceError('capability_unavailable') from None

    def handle(self, request, now):
        request_id = identity(request.get('id'))
        kind, payload = request.get('kind'), request.get('payload')
        if kind not in ACTIONS or not isinstance(payload, dict) or set(request) - {'id', 'kind', 'payload', 'at'}:
            raise MaintenanceError('invalid_task_payload')
        if kind == 'capabilities':
            if payload:
                raise MaintenanceError('invalid_task_payload')
            return {'id': request_id, 'status': 'succeeded', 'error_code': None, 'result': {
                'bridge_verified': True, 'observed_at': iso(now), 'owner_proof_required': True,
                'owner_reader_configured': callable(self.authority_loader),
                'credential_executor_configured': self.credentials is not None,
                'postbox_cleanup': self.postbox_cleanup.capabilities() if self.postbox_cleanup else {'configured': False},
                'release': self.releases.capabilities() if self.releases else {'deploy': False, 'rollback': False}}}
        if kind == 'postbox_cleanup':
            if self.postbox_cleanup is None:
                raise MaintenanceError('capability_unavailable')
            return self.postbox_cleanup.handle(request, now)
        if kind == 'credential_change':
            if self.credentials is None or set(payload) != {'request_id'}:
                raise MaintenanceError('capability_unavailable')
            identity(payload['request_id'])
            result = self.credentials.handle(request_id, now)
            status = 'uncertain' if result['status'] == 'uncertain' else 'failed' if result['status'] == 'failed' else 'succeeded'
            return {'id': request_id, 'status': status, 'error_code':
                    'external_result_unknown' if status == 'uncertain' else 'capability_unavailable' if status == 'failed' else None,
                    'result': result}
        if kind == 'receipt':
            if set(payload) != {'request_id'}:
                raise MaintenanceError('invalid_task_payload')
            path = self.receipts / (identity(payload['request_id']) + '.json')
            if not path.exists():
                raise MaintenanceError('task_not_found')
            saved = json.loads(path.read_text())
            return {'id': request_id, 'status': 'succeeded', 'error_code': None,
                    'result': {key: saved[key] for key in ('id', 'kind', 'status', 'error_code', 'result', 'created_at')}}
        # Check the independent immutable owner proof before even creating a
        # lock/intent file. A business worker's Unix UID is not owner authority.
        proof = self._authorize(request_id, kind, payload, now)
        with local_file_lock(self.receipts / (request_id + '.lock')) as acquired:
            if acquired:
                return self._handle_locked(request, now, proof)
            # Another local thread already owns this exact intent. Reading its
            # durable receipt never replays the operation or waits for a dump.
            path = self.receipts / (request_id + '.json')
            if path.exists():
                saved = json.loads(path.read_text())
                expected = hashlib.sha256(json.dumps({'kind': request.get('kind'), 'payload': request.get('payload')},
                    sort_keys=True, separators=(',', ':')).encode()).hexdigest()
                if saved['request_hash'] != expected:
                    raise MaintenanceError('idempotency_conflict')
                return saved
            return {'id': request_id, 'status': 'uncertain', 'error_code': 'external_result_unknown', 'result': None}

    def _authorize(self, request_id, kind, payload, now):
        from .central_release import ReleaseError, verify_authority
        if not callable(self.authority_loader):
            raise MaintenanceError('capability_unavailable')
        try:
            return verify_authority(self.authority_loader(request_id), request_id, payload,
                                    now, kinds={kind})
        except ReleaseError as error:
            raise MaintenanceError('lease_lost' if error.code == 'lease_lost' else 'capability_unavailable') from None
        except Exception:
            raise MaintenanceError('capability_unavailable') from None

    def _handle_locked(self, request, now, proof):
        request_id = identity(request.get('id'))
        kind, payload = request.get('kind'), request.get('payload')
        if kind not in ACTIONS or not isinstance(payload, dict) or set(request) - {'id', 'kind', 'payload', 'at'}:
            raise MaintenanceError('invalid_task_payload')
        path = self.receipts / (request_id + '.json')
        value_hash = hashlib.sha256(json.dumps({'kind': kind, 'payload': payload},
            sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        if path.exists():
            previous = json.loads(path.read_text())
            if previous['request_hash'] != value_hash:
                raise MaintenanceError('idempotency_conflict')
            return previous
        self._authorize(request_id, kind, payload, self.clock() if self.clock else now)
        receipt = {'id': request_id, 'kind': kind, 'request_hash': value_hash,
                   'status': 'uncertain', 'error_code': 'external_result_unknown',
                   'created_at': iso(now), 'result': None}
        # Intent is durable before running systemctl, dump or filesystem writes.
        atomic_json(path, receipt)
        stamp = parse_date(request.get('at')) if request.get('at') else None
        if 'at' in request and (stamp is None or not -5 <= (now - stamp).total_seconds() <= 60):
            receipt.update(status='failed', error_code='lease_lost')
            atomic_json(path, receipt)
            return receipt
        try:
            if kind == 'service_action':
                result = self.service_action(payload)
            elif kind in ('backup', 'verify_backup'):
                with local_file_lock(self.backups.parent / 'backup.lock') as acquired:
                    if not acquired:
                        raise MaintenanceError('module_paused')
                    result = self.backup(payload, now) if kind == 'backup' else self.verify_backup(payload)
            elif kind == 'release_preflight':
                if self.releases is None or set(payload) != {'action', 'candidate_sha'}:
                    raise MaintenanceError('capability_unavailable')
                result = self.releases.preflight(action=payload['action'], candidate_sha=payload['candidate_sha'],
                                                actor=proof['actor'], now=now)
            elif kind in ('deploy_release', 'rollback_release'):
                if self.releases is None:
                    raise MaintenanceError('capability_unavailable')
                result = self.releases.execute(request_id=request_id, payload=payload, now=now)
                receipt.update(status=result['status'], error_code='external_result_unknown'
                    if result['status'] == 'uncertain' else 'capability_unavailable' if result['status'] == 'failed' else None,
                    result=result)
                atomic_json(path, receipt)
                return receipt
            else:
                if set(payload) != {'request_id'}:
                    raise MaintenanceError('invalid_task_payload')
                other = self.receipts / (identity(payload['request_id']) + '.json')
                if not other.exists():
                    raise MaintenanceError('task_not_found')
                saved = json.loads(other.read_text())
                result = {key: saved[key] for key in ('id', 'kind', 'status', 'error_code', 'result', 'created_at')}
            receipt.update(status='succeeded', error_code=None, result=result)
        except MaintenanceError as error:
            receipt.update(status='failed', error_code=error.code)
        except subprocess.TimeoutExpired:
            receipt.update(status='uncertain', error_code='external_result_unknown')
        except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError):
            receipt.update(status='failed', error_code='capability_unavailable')
        atomic_json(path, receipt)
        return receipt

    def service_action(self, payload):
        if set(payload) != {'module', 'action'} or payload.get('module') not in SERVICES:
            raise MaintenanceError('invalid_task_payload')
        module, action = payload['module'], payload.get('action')
        if action not in ('start', 'stop', 'restart', 'status'):
            raise MaintenanceError('invalid_task_payload')
        if module not in ('central_worker', 'publisher') and action in ('start', 'restart'):
            raise MaintenanceError('capability_unavailable')
        unit = SERVICES[module]
        if action != 'status':
            result = self.runner(['systemctl', action, unit], capture_output=True, timeout=30, check=False)
            if result.returncode:
                raise MaintenanceError('capability_unavailable')
        result = self.runner(['systemctl', 'show', unit, '--property=ActiveState,SubState,UnitFileState'],
                             capture_output=True, timeout=10, check=False)
        if result.returncode:
            raise MaintenanceError('capability_unavailable')
        raw = result.stdout.decode() if isinstance(result.stdout, bytes) else result.stdout
        allowed = {'ActiveState': {'active', 'inactive', 'failed', 'activating', 'deactivating', 'reloading'},
                   'SubState': {'running', 'waiting', 'dead', 'exited', 'failed', 'start', 'stop', 'auto-restart'},
                   'UnitFileState': {'enabled', 'disabled', 'static', 'masked', 'indirect', 'generated', 'transient'}}
        state = {}
        for line in raw.splitlines():
            key, _, value = line.partition('=')
            if key in allowed and value in allowed[key]:
                state[key] = value
        if 'ActiveState' not in state:
            raise MaintenanceError('capability_unavailable')
        applied = action == 'status' or (action == 'stop' and state['ActiveState'] == 'inactive') or (
            action in ('start', 'restart') and state['ActiveState'] == 'active')
        return {'module': module, 'action': action, 'observed': state, 'applied': applied,
                'remote_queue_cancelled': False}

    def backup(self, payload, now):
        if set(payload) - {'backup_id'}:
            raise MaintenanceError('invalid_task_payload')
        backup_id = identity(payload.get('backup_id') or str(uuid.uuid4()))
        destination = self.backups / backup_id
        if destination.exists():
            raise MaintenanceError('idempotency_conflict')
        staging = private_directory(self.backups / ('.pending-' + backup_id))
        records, missing, sqlite_count = [], [], 0
        try:
            for name, source in self.sources.items():
                source = Path(source)
                if not source.exists():
                    missing.append(name)
                    continue
                if Path(name).name != name or source.is_symlink() or any(parent.is_symlink() for parent in source.parents):
                    raise MaintenanceError('capability_unavailable')
                target = staging / name
                if source.is_dir():
                    for current in source.rglob('*'):
                        if current.is_symlink():
                            raise MaintenanceError('capability_unavailable')
                    shutil.copytree(source, target)
                elif source.suffix in ('.sqlite', '.sqlite3', '.db'):
                    with closing(sqlite3.connect('file:' + str(source) + '?mode=ro', uri=True)) as original:
                        with closing(sqlite3.connect(target)) as copied:
                            original.backup(copied)
                    sqlite_count += 1
                elif source.is_file():
                    shutil.copyfile(source, target)
                else:
                    raise MaintenanceError('capability_unavailable')
            database = 'sqlite_snapshot' if sqlite_count else 'not_configured'
            if self.database_url:
                self._postgres_dump(staging / 'database.dump')
                database = 'postgres_dump'
            for path in staging.rglob('*'):
                if path.is_file():
                    path.chmod(0o600)
                    records.append({'path': path.relative_to(staging).as_posix(), 'size': path.stat().st_size,
                                    'sha256': digest(path)})
                elif path.is_dir():
                    path.chmod(0o700)
            if not records:
                raise MaintenanceError('capability_unavailable')
            manifest = {'version': 1, 'backup_id': backup_id, 'created_at': iso(now),
                        'database': database, 'files': records, 'missing_sources': missing}
            atomic_json(staging / 'manifest.json', manifest)
            staging.rename(destination)
            return {'backup_id': backup_id, 'files': len(records), 'database': database,
                    'integrity_verified': True, 'restore_verified': False, 'missing_sources': missing,
                    'complete': database != 'not_configured' and not missing}
        finally:
            if staging.exists():
                shutil.rmtree(staging)

    def _postgres_dump(self, output):
        values = postgres_service_parameters(self.database_url)
        tool = self._postgres_tool('pg_dump')
        service = output.parent / '.pg-service'
        descriptor = os.open(service, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(descriptor, 'w') as handle:
                handle.write('[central_backup]\n' + ''.join(key + '=' + value + '\n' for key, value in values.items()))
            environment = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'PGSERVICEFILE': str(service),
                           'PGSERVICE': 'central_backup', 'LANG': 'C.UTF-8'}
            result = self.runner([tool, '--dbname=service=central_backup', '--format=custom', '--no-owner',
                '--no-acl', '--schema=xautoposter', '--schema=xstudio', '--schema=xcontrol', '--file=' + str(output)],
                env=environment, capture_output=True, timeout=900, check=False)
            if result.returncode or not output.is_file() or output.stat().st_size == 0:
                raise MaintenanceError('capability_unavailable')
        finally:
            service.unlink(missing_ok=True)

    def verify_backup(self, payload):
        if set(payload) != {'backup_id'}:
            raise MaintenanceError('invalid_task_payload')
        backup_id = identity(payload['backup_id'])
        folder = self.backups / backup_id
        if folder.is_symlink() or not folder.is_dir():
            raise MaintenanceError('task_not_found')
        manifest = json.loads((folder / 'manifest.json').read_text())
        if manifest.get('backup_id') != backup_id or manifest.get('version') != 1 or not manifest.get('files'):
            raise MaintenanceError('capability_unavailable')
        sqlite_count, postgres, postgres_verified = 0, False, False
        with tempfile.TemporaryDirectory(prefix='.restore-check-', dir=self.backups) as directory:
            isolated = Path(directory)
            for record in manifest['files']:
                relative = Path(record['path'])
                if relative.is_absolute() or '..' in relative.parts:
                    raise MaintenanceError('capability_unavailable')
                source = folder / relative
                if source.is_symlink() or any(parent.is_symlink() for parent in source.parents) or not source.is_file() or source.stat().st_size != record['size'] or digest(source) != record['sha256']:
                    raise MaintenanceError('capability_unavailable')
                target = isolated / relative
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                shutil.copyfile(source, target)
                if target.suffix in ('.sqlite', '.sqlite3', '.db'):
                    with closing(sqlite3.connect(target)) as connection:
                        if connection.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                            raise MaintenanceError('capability_unavailable')
                    sqlite_count += 1
                if target.name == 'database.dump':
                    postgres = True
                    result = self.runner([self._postgres_tool('pg_restore'), '--list', str(target)], capture_output=True, timeout=60, check=False)
                    if result.returncode:
                        raise MaintenanceError('capability_unavailable')
                    if self.verify_database_url:
                        postgres_verified = self._isolated_postgres_restore(target, isolated)
        return {'backup_id': backup_id, 'integrity_verified': True, 'isolated_sqlite_restores': sqlite_count,
                'postgres_archive_readable': postgres, 'postgres_restore_verified': postgres_verified,
                'restore_verified': postgres_verified if postgres else sqlite_count > 0,
                'production_modified': False, 'verification_scope': 'isolated_postgres_database' if postgres_verified else ('archive_integrity_only' if postgres else 'sqlite_snapshots_only')}


    def _isolated_postgres_restore(self, archive, workspace):
        """Restore only to a newly created disposable loopback database.

        A production database is never accepted as the restore destination. The
        administrator URL is used only to create/drop a fresh random database.
        """
        parsed = urlsplit(self.verify_database_url)
        if (parsed.scheme not in ('postgres', 'postgresql')
                or parsed.hostname not in ('127.0.0.1', 'localhost', '::1')
                or not ('test' in parsed.path.lower() or parsed.path == '/postgres')):
            raise MaintenanceError('capability_unavailable')
        import psycopg
        from psycopg import sql
        parameters = postgres_service_parameters(self.verify_database_url, default_sslmode=None)
        tool = self._postgres_tool('pg_restore')
        database = 'xcentral_verify_' + uuid.uuid4().hex
        service = workspace / '.verify-service'
        created = False
        try:
            with psycopg.connect(self.verify_database_url, autocommit=True, connect_timeout=10) as admin:
                admin.execute(sql.SQL('CREATE DATABASE {} TEMPLATE template0').format(sql.Identifier(database)))
                created = True
                target_parameters = parameters | {'dbname': database}
                fields = target_parameters
                if any(value != value.strip() or any(character in value for character in ('\n', '\r', '\x00'))
                       for value in fields.values()):
                    raise MaintenanceError('capability_unavailable')
                descriptor = os.open(service, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(descriptor, 'w') as handle:
                    handle.write('[central_verify]\n' + ''.join(key + '=' + value + '\n' for key, value in fields.items()))
                environment = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'PGSERVICEFILE': str(service),
                               'PGSERVICE': 'central_verify', 'LANG': 'C.UTF-8'}
                result = self.runner([tool, '--dbname=service=central_verify', '--exit-on-error',
                    '--no-owner', '--no-acl', str(archive)], env=environment,
                    capture_output=True, timeout=300, check=False)
                if result.returncode:
                    raise MaintenanceError('capability_unavailable')
                with psycopg.connect(**target_parameters, autocommit=True) as restored:
                    tables = restored.execute("SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                        "WHERE n.nspname IN ('xautoposter','xstudio','xcontrol') AND c.relkind='r'").fetchone()[0]
                    if not tables:
                        raise MaintenanceError('capability_unavailable')
                    # Recovered authority is quarantined in this isolated DB.
                    if restored.execute("SELECT to_regclass('xcontrol.central_control')").fetchone()[0]:
                        restored.execute('UPDATE xcontrol.central_control SET desired_paused=1,revision=revision+1 WHERE id=1')
                    if restored.execute("SELECT to_regclass('xcontrol.central_switches')").fetchone()[0]:
                        restored.execute("UPDATE xcontrol.central_switches SET desired_paused=1,revision=revision+1 WHERE module='global'")
                admin.execute(sql.SQL('DROP DATABASE {}').format(sql.Identifier(database)))
                created = False
                return True
        except MaintenanceError:
            raise
        except Exception:
            raise MaintenanceError('capability_unavailable') from None
        finally:
            service.unlink(missing_ok=True)
            if created:
                try:
                    with psycopg.connect(self.verify_database_url, autocommit=True, connect_timeout=10) as admin:
                        admin.execute(sql.SQL('DROP DATABASE {} WITH (FORCE)').format(sql.Identifier(database)))
                except Exception:
                    raise MaintenanceError('capability_unavailable') from None


def peer_uid(connection):
    if hasattr(socket, 'SO_PEERCRED'):
        return struct.unpack('3i', connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1]
    if hasattr(connection, 'getpeereid'):
        return connection.getpeereid()[0]
    raise MaintenanceError('capability_unavailable')


def validate_manager_role(db):
    """Root's proof reader has one read-only role and no worker/owner rights."""
    if not db.pg:
        raise MaintenanceError('capability_unavailable')
    try:
        row = db.one("SELECT rolsuper,rolbypassrls,rolcreatedb,rolcreaterole,rolreplication,rolinherit FROM pg_roles WHERE rolname=session_user")
        member = db.one("SELECT pg_has_role(session_user,'xcontrol_manager','MEMBER') AS allowed,EXISTS(SELECT FROM pg_roles r WHERE pg_has_role(session_user,r.oid,'MEMBER') AND r.rolname NOT IN (session_user,'xcontrol_manager')) AS unsafe")
        extra = db.one("SELECT EXISTS(SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname!~'^pg_' AND n.nspname<>'information_schema' AND c.relkind IN ('r','p','v','m','f') AND (c.relowner IN (SELECT oid FROM pg_roles WHERE rolname IN (session_user,'xcontrol_manager')) OR has_table_privilege('xcontrol_manager',c.oid,'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') OR has_any_column_privilege('xcontrol_manager',c.oid,'INSERT,UPDATE,REFERENCES'))) AS unsafe")
        if not row or any(row.values()) or not member or not member['allowed'] or member['unsafe'] or not extra or extra['unsafe']:
            raise ValueError
        db.execute('SET ROLE xcontrol_manager')
    except Exception:
        raise MaintenanceError('capability_unavailable') from None


def authority_reader(url, *, credentials=False):
    # Each call gets its own short-lived connection; socket threads never share
    # a driver session, and a worker never supplies a database URL or raw proof.
    def read(task_id):
        if not isinstance(url, str) or not url.startswith(('postgresql://', 'postgres://')):
            raise MaintenanceError('capability_unavailable')
        from .database import Database
        with closing(Database(url)) as db:
            if credentials:
                from .central_credentials import load_authority, validate_credential_manager_role
                validate_credential_manager_role(db)
            else:
                from .central_release import load_authority
                validate_manager_role(db)
            return load_authority(db, task_id)
    return read


def serve(manager, socket_path, allowed_uid):
    destination = Path(socket_path)
    private_directory(destination.parent)
    if destination.is_symlink():
        raise MaintenanceError('capability_unavailable')
    if destination.exists():
        details = destination.stat()
        if not stat.S_ISSOCK(details.st_mode) or details.st_uid != os.geteuid():
            raise MaintenanceError('capability_unavailable')
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(1)
            try:
                probe.connect(str(destination))
            except ConnectionRefusedError:
                destination.unlink()
            except OSError:
                raise MaintenanceError('capability_unavailable') from None
            else:
                raise MaintenanceError('capability_unavailable')
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(destination))
        destination.chmod(0o660)
        listener.listen(4)
        slots = threading.BoundedSemaphore(4)
        def dispatch(connection):
            with connection:
                connection.settimeout(5)
                try:
                    if peer_uid(connection) not in (0, allowed_uid):
                        raise MaintenanceError('capability_unavailable')
                    request = json.loads(receive_line(connection))
                    response = manager.handle(request, datetime.now(UTC))
                    connection.sendall(json.dumps(response, separators=(',', ':')).encode() + b'\n')
                except (OSError, ValueError, CentralControlError):
                    # Never echo request content, command stderr or credentials.
                    return
                finally:
                    slots.release()
        try:
            with ThreadPoolExecutor(max_workers=4, thread_name_prefix='central-manager') as pool:
                while True:
                    connection, _ = listener.accept()
                    if not slots.acquire(blocking=False):
                        connection.close()
                        continue
                    pool.submit(dispatch, connection)
        finally:
            destination.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('command', choices=('serve',))
    parser.add_argument('--socket', default='/run/x-central-manager/control.sock')
    parser.add_argument('--state', default='/var/lib/xautoposter')
    parser.add_argument('--backups', default='/var/lib/x-central-manager/backups')
    parser.add_argument('--allowed-uid', type=int)
    args = parser.parse_args(argv)
    if os.name != 'posix' or not hasattr(os, 'geteuid') or os.geteuid() != 0:
        parser.error('The restricted manager requires a separately installed local service')
    import pwd
    allowed_uid = args.allowed_uid if args.allowed_uid is not None else pwd.getpwnam('xautoposter').pw_uid
    credentials = None
    if os.environ.get('CENTRAL_CREDENTIALS_ENABLED') == 'true':
        from .central_credentials import CredentialManager
        from .central_credential_runtime import build_credential_callbacks
        credentials = CredentialManager(authority_loader=authority_reader(
            os.environ.get('CENTRAL_MANAGER_CREDENTIAL_DATABASE_URL'), credentials=True),
            key_id=os.environ.get('CENTRAL_CREDENTIAL_KEY_ID', ''),
            **build_credential_callbacks(os.environ), clock=lambda: datetime.now(UTC))
    # First installation is manual. This fixed root adapter stays disabled
    # until its separately installed policy, helpers and identities are valid.
    from .central_release_runtime import build_release_manager
    loader = authority_reader(os.environ.get('CENTRAL_MANAGER_CONTROL_DATABASE_URL'))
    releases = build_release_manager(os.environ, loader)
    from .central_postbox_runtime import build_postbox_cleanup
    postbox_cleanup = build_postbox_cleanup(os.environ,
        receipts=Path(args.backups).parent / 'postbox-cleanup', clock=lambda: datetime.now(UTC))
    manager = MaintenanceManager(state=args.state, backups=args.backups, database_url=os.environ.get('CENTRAL_BACKUP_DATABASE_URL'),
        verify_database_url=os.environ.get('CENTRAL_VERIFY_DATABASE_URL'), credentials=credentials,
        authority_loader=loader, releases=releases, postbox_cleanup=postbox_cleanup,
        clock=lambda: datetime.now(UTC))
    serve(manager, args.socket, allowed_uid)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
