"""Immutable host controller. Install outside releases; never execute candidate code as root."""
import argparse
import contextlib
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import tarfile
import time
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, HTTPRedirectHandler, build_opener

REPOSITORY = 'lesanderst2of-hash/x-'
SHA = re.compile(r'[0-9a-f]{40}')
API = 'https://api.github.com/repos/' + REPOSITORY
STATES = {'idle', 'debouncing', 'validating', 'waiting_for_worker', 'deployed',
          'failed', 'manual_review_required', 'rolled_back', 'rollback_failed',
          'check_failed', 'blocked', 'interrupted', 'superseded'}
ERRORS = {'github_unavailable', 'credentials_missing', 'download_failed', 'archive_invalid',
          'protected_change', 'verification_failed', 'post_health_failed', 'rollback_failed',
          'interrupted', 'configuration_changed', 'external_release_change',
          'baseline_unverified', 'configuration_invalid', 'worker_state_unknown', 'disk_space_low', 'cleanup_failed'}


class DeployError(Exception):
    def __init__(self, code):
        super().__init__(code if code in ERRORS else 'verification_failed')
        self.code = str(self)


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def atomic_json(path, value, mode=0o600):
    path = Path(path)
    temp = path.with_name(path.name + '.tmp')
    with open(temp, 'w', encoding='utf-8') as handle:
        os.chmod(temp, mode)
        json.dump(value, handle, ensure_ascii=False, sort_keys=True)
        handle.write('\n')
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, path)
    fsync_dir(path.parent)


def fsync_dir(path):
    fd = os.open(path, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextlib.contextmanager
def lock(path):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def file_hash(path):
    result = hashlib.sha256()
    with open(path, 'rb') as handle:
        for block in iter(lambda: handle.read(65536), b''):
            result.update(block)
    return result.hexdigest()


def manifest(root, *, ignore=()):
    root = Path(root)
    result = {}
    for path in sorted(root.rglob('*')):
        if set(path.relative_to(root).parts) & set(ignore):
            continue
        if '__pycache__' in path.parts or path.name.endswith('.pyc'):
            continue
        mode = path.lstat().st_mode
        if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode) or stat.S_ISLNK(mode)):
            raise DeployError('verification_failed')
        if path.is_symlink():
            result[path.relative_to(root).as_posix()] = 'link:' + os.readlink(path)
        elif path.is_file():
            result[path.relative_to(root).as_posix()] = file_hash(path)
    return result


def extract_archive(data, destination):
    """Only ordinary files below one archive prefix, with bounded expansion."""
    destination = Path(destination)
    destination.mkdir(parents=True)
    prefix, count, total, seen = None, 0, 0, set()
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode='r|gz') as archive:
            for member in archive:
                count += 1
                if count > 4000 or member.size < 0:
                    raise DeployError('archive_invalid')
                path = PurePosixPath(member.name)
                if (path.is_absolute() or '..' in path.parts or '\\' in member.name
                        or not path.parts or '.git' in path.parts or '.venv' in path.parts
                        or member.issym() or member.islnk() or not (member.isdir() or member.isfile())):
                    raise DeployError('archive_invalid')
                prefix = prefix or path.parts[0]
                if path.parts[0] != prefix:
                    raise DeployError('archive_invalid')
                relative = Path(*path.parts[1:])
                if not path.parts[1:]:
                    if member.isdir():
                        continue
                    raise DeployError('archive_invalid')
                target = destination / relative
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                total += member.size
                if total > 50_000_000 or member.size > 8_000_000 or relative in seen:
                    raise DeployError('archive_invalid')
                seen.add(relative)
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.extractfile(member) as source, open(target, 'xb') as output:
                    shutil.copyfileobj(source, output, length=65536)
                target.chmod(0o755 if member.mode & 0o111 else 0o644)
    except (tarfile.TarError, OSError, ValueError, EOFError) as error:
        raise DeployError('archive_invalid') from error
    required = ('xautoposter/__init__.py', 'deploy/hourly.py', 'requirements.txt', 'config/settings.json')
    if not all((destination / name).is_file() for name in required):
        raise DeployError('archive_invalid')
    return manifest(destination)


def risk_categories(before, after, candidate):
    changed = {name for name in before.keys() | after.keys() if before.get(name) != after.get(name)}
    risks = set()
    for name in changed:
        lower = name.lower()
        if (lower.startswith('sql/') or lower.endswith('.sql') or name in ('xautoposter/schema.sql', 'xautoposter/database.py')
                or 'migration' in lower):
            risks.add('database_change')
        if (Path(name).name.startswith(('requirements', 'Pipfile'))
                or Path(name).name in ('pyproject.toml', 'uv.lock', 'poetry.lock', 'pip.conf', '.gitmodules',
                                        'setup.py', 'setup.cfg', 'pylock.toml', 'package.json',
                                        'package-lock.json', 'pnpm-lock.yaml', 'yarn.lock', '.npmrc')):
            risks.add('dependency_change')
        if name.startswith('deploy/'):
            risks.add('deployment_control_change')
        if name.startswith('config/') or name == 'xautoposter/config.py':
            risks.add('production_config_change')
        if (name.startswith('.github/') or Path(name).name.startswith('.env')
                or name == 'xautoposter/security.py'
                or (re.search(r'(?:^|/)(?:auth|authorization|permissions?|credentials?|security)[_.]', lower)
                    and name != 'cloud-console/tests/security.test.mjs')):
            risks.add('credential_or_permission_change')
        if name.startswith('xautoposter/') and name.endswith('.py') and name in after:
            # Conservative static tripwire, not a claim to prove arbitrary code safe.
            text = (candidate / name).read_text(encoding='utf-8')
            if re.search(r'(?i)\b(?:CREATE\s+(?:TABLE|SCHEMA|FUNCTION|POLICY)|ALTER\s+(?:TABLE|ROLE)|DROP\s+(?:TABLE|SCHEMA|DATABASE|ROLE|INDEX|VIEW)|TRUNCATE\s+(?:TABLE|public\.|xautoposter\.)|(?:GRANT|REVOKE)\s+(?:SELECT|INSERT|UPDATE|DELETE|ALL|EXECUTE|USAGE))', text):
                risks.add('database_change')
    return sorted(risks)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GitHub:
    def __init__(self, token):
        self.token = token
        self.opener = build_opener(NoRedirect)

    def get(self, url, *, etag=None, maximum=500000):
        for _ in range(4):
            parsed = urlsplit(url)
            if (parsed.scheme != 'https' or parsed.hostname not in ('api.github.com', 'codeload.github.com')
                    or parsed.port not in (None, 443) or parsed.username or parsed.password or parsed.fragment):
                raise DeployError('github_unavailable')
            prefix = '/repos/' + REPOSITORY + '/' if parsed.hostname == 'api.github.com' else '/' + REPOSITORY + '/'
            if not parsed.path.startswith(prefix):
                raise DeployError('github_unavailable')
            headers = {'Accept': 'application/vnd.github+json', 'User-Agent': 'x-autoposter-deploy',
                       'X-GitHub-Api-Version': '2022-11-28'}
            if parsed.hostname == 'api.github.com':
                headers['Authorization'] = 'Bearer ' + self.token
            if isinstance(etag, str) and len(etag) <= 256 and not re.search(r'[\r\n]', etag):
                headers['If-None-Match'] = etag
            try:
                response = self.opener.open(Request(url, headers=headers), timeout=20)
            except HTTPError as error:
                if error.code == 304:
                    return None, etag
                if error.code in (301, 302, 303, 307, 308):
                    url = error.headers.get('Location', '')
                    continue
                raise DeployError('github_unavailable') from error
            except (OSError, URLError) as error:
                raise DeployError('github_unavailable') from error
            with response:
                data = response.read(maximum + 1)
                if len(data) > maximum:
                    raise DeployError('github_unavailable')
                return data, response.headers.get('ETag')
        raise DeployError('github_unavailable')

    def latest(self, etag=None):
        data, result_etag = self.get(API + '/branches/main', etag=etag)
        if data is None:
            return None, result_etag
        try:
            value = json.loads(data)
            commit = value['commit']['sha']
            if value['name'] != 'main' or not SHA.fullmatch(commit):
                raise ValueError()
            return commit, result_etag
        except (KeyError, TypeError, ValueError) as error:
            raise DeployError('github_unavailable') from error

    def archive(self, commit):
        if not SHA.fullmatch(commit):
            raise DeployError('download_failed')
        try:
            return self.get(API + '/tarball/' + commit, maximum=8_000_000)[0]
        except DeployError as error:
            raise DeployError('download_failed') from error


class Host:
    """All executable helper paths are installed root-owned outside candidate releases."""
    def __init__(self, cfg):
        self.cfg = cfg
        self.base = Path(cfg['release_root'])
        self.state_root = Path(cfg['state_root'])

    def release(self, commit):
        if not SHA.fullmatch(commit):
            raise DeployError('baseline_unverified')
        return self.base / 'releases' / commit

    def current(self):
        path = self.base / 'current'
        if not path.is_symlink():
            raise DeployError('baseline_unverified')
        resolved = path.resolve()
        commit = resolved.name
        if not SHA.fullmatch(commit) or resolved != self.release(commit).resolve():
            raise DeployError('baseline_unverified')
        marker = json.loads((resolved / 'verified.json').read_text())
        if marker.get('sha') != commit:
            raise DeployError('baseline_unverified')
        return commit

    def transition(self):
        path = self.base / 'transition.json'
        return json.loads(path.read_text()) if path.exists() else None

    def begin_switch(self, value):
        atomic_json(self.base / 'transition.json', value, 0o644)

    def end_switch(self):
        (self.base / 'transition.json').unlink(missing_ok=True)
        fsync_dir(self.base)

    def activate(self, commit):
        self.release(commit).joinpath('verified.json').stat()
        temp = self.base / 'current.tmp'
        temp.unlink(missing_ok=True)
        temp.symlink_to(self.release(commit))
        os.replace(temp, self.base / 'current')
        fsync_dir(self.base)

    def config_hash(self):
        return file_hash(self.cfg['production_config'])

    def worker_busy(self):
        result = subprocess.run(['systemctl', 'show', 'x-autoposter.service', '-p', 'ActiveState', '--value'],
                                capture_output=True, text=True, timeout=10, check=False)
        value = result.stdout.strip()
        if result.returncode or value not in ('active', 'activating', 'deactivating', 'reloading', 'inactive', 'failed'):
            raise DeployError('worker_state_unknown')
        return value not in ('inactive', 'failed')

    def sandbox(self, source, venv, config, *, health=False):
        import uuid
        stage = 'health' if health else 'verify'
        command = ['systemd-run', '--quiet', '--wait', '--pipe', '--collect',
                   '--unit=x-autoposter-verify-' + uuid.uuid4().hex,
                   '--property=User=xautoposter-verify', '--property=Group=xautoposter-verify',
                   '--property=PrivateNetwork=yes', '--property=PrivateTmp=yes',
                   '--property=SystemCallFilter=~@mount @reboot @swap @module @raw-io',
                   '--property=RestrictNamespaces=yes', '--property=CapabilityBoundingSet=',
                   '--property=RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6',
                   '--property=ProtectSystem=strict', '--property=ProtectHome=yes',
                   '--property=NoNewPrivileges=yes', '--property=RestrictSUIDSGID=yes',
                   '--property=MemoryMax=256M', '--property=CPUQuota=20%', '--property=TasksMax=48',
                   '--property=RuntimeMaxSec=360', '--property=KillMode=control-group',
                   '--property=LimitFSIZE=64M',
                   '--property=InaccessiblePaths=/etc/xautoposter /var/lib/xautoposter /run/credentials',
                   '--property=ReadWritePaths=' + str(source.parent) if not health else '--property=ReadOnlyPaths=' + str(source.parent),
                   '--setenv=PYTHONDONTWRITEBYTECODE=1', '--setenv=PYTHONUTF8=1', '--setenv=HOME=/tmp',
                   str(venv / 'bin/python'), '-I', '/usr/local/lib/xautoposter-deploy/verify.py',
                   '--source', str(source), '--config', str(config), '--mode', stage]
        clean = {'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'LANG': 'C.UTF-8'}
        try:
            result = subprocess.run(command, env=clean, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, timeout=390, check=False)
            return result.returncode == 0
        except subprocess.TimeoutExpired:
            # RuntimeMaxSec/KillMode also ensure a candidate cannot outlive verification.
            return False

    def prepare(self, commit, data, previous):
        stage = self.base / 'staging' / commit
        if stage.exists():
            shutil.rmtree(stage)
        stage.mkdir()
        sources = extract_archive(data, stage / 'source')
        old = json.loads((self.release(previous) / 'verified.json').read_text())
        if manifest(self.release(previous) / 'source') != old['source_manifest']:
            raise DeployError('external_release_change')
        risks = risk_categories(old['source_manifest'], sources, stage / 'source')
        # One exact bootstrap commit may contain the host-control code that the
        # operator just reviewed/installed manually. No dependency/DB bypass.
        if commit == self.cfg.get('approved_bootstrap_sha'):
            risks = [r for r in risks if r != 'deployment_control_change']
        if risks:
            shutil.rmtree(stage)
            return risks
        size = sum(p.stat().st_size for p in (self.release(previous) / 'venv').rglob('*')
                   if p.is_file() and not p.is_symlink())
        if shutil.disk_usage(self.base).free < size + 512_000_000:
            raise DeployError('disk_space_low')
        shutil.copytree(self.release(previous) / 'venv', stage / 'venv', symlinks=True)
        config = self.snapshot_config(commit)
        before_venv = manifest(stage / 'venv')
        self._ownership(stage, 'xautoposter-verify')
        if not self.sandbox(stage / 'source', stage / 'venv', config):
            raise DeployError('verification_failed')
        if manifest(stage / 'source') != sources or manifest(stage / 'venv') != before_venv:
            raise DeployError('verification_failed')
        self._ownership(stage, 'root')
        atomic_json(stage / 'verified.json', {'sha': commit, 'source_manifest': sources,
                                             'validated_at': stamp()}, 0o644)
        destination = self.release(commit)
        if destination.exists():
            raise DeployError('baseline_unverified')
        os.replace(stage, destination)
        fsync_dir(destination.parent)
        return []

    def snapshot_config(self, commit):
        config = self.state_root / 'config-check' / commit / 'settings.json'
        config.parent.mkdir(parents=True, exist_ok=True)
        config.parent.chmod(0o755)
        value = json.loads(Path(self.cfg['production_config']).read_text())
        encoded = json.dumps(value)
        if re.search(r'(?i)sk-(?:proj-)?[\w-]{16,}|github_pat_|ghp_|postgres(?:ql)?://|[?&](?:token|password|api_key)=', encoded):
            raise DeployError('configuration_invalid')
        def secret_fields(value):
            if isinstance(value, dict):
                return any((key.lower() in ('api_key', 'password', 'secret', 'database_url', 'auth_token')
                            and bool(item)) or secret_fields(item) for key, item in value.items())
            return isinstance(value, list) and any(secret_fields(item) for item in value)
        if secret_fields(value):
            raise DeployError('configuration_invalid')
        atomic_json(config, value, 0o444)
        return config

    @staticmethod
    def _ownership(path, owner):
        import pwd
        account = pwd.getpwnam(owner)
        for entry in [path, *path.rglob('*')]:
            os.chown(entry, account.pw_uid, account.pw_gid, follow_symlinks=False)
            if not entry.is_symlink():
                entry.chmod((0o755 if entry.is_dir() or entry.stat().st_mode & 0o111 else 0o644))

    def healthy(self, commit):
        location = self.release(commit)
        config = self.state_root / 'config-check' / commit / 'settings.json'
        if not config.exists():
            return False
        return self.sandbox(location / 'source', location / 'venv', config, health=True)

    def prune(self, active, previous, prepared=None):
        keep = {active, previous, prepared}
        for root in (self.base / 'releases', self.base / 'staging'):
            for path in root.iterdir():
                if SHA.fullmatch(path.name) and path.name not in keep and path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)

    def is_held(self):
        return (self.base / 'HOLD').exists()

    def hold(self):
        atomic_json(self.base / 'HOLD', {'reason': 'manual_verification_required'}, 0o644)

    @contextlib.contextmanager
    def publication_lock(self):
        with lock(self.cfg['release_lock']) as first:
            if not first:
                yield False
                return
            with lock(self.cfg['hourly_lock']) as second:
                yield second


class Controller:
    def __init__(self, cfg, github, host=None, clock=time.time):
        self.cfg, self.github, self.clock = cfg, github, clock
        self.host = host or Host(cfg)
        self.root = Path(cfg['state_root'])
        self.state_path = self.root / 'state.json'
        self.state = json.loads(self.state_path.read_text())

    def save(self):
        atomic_json(self.state_path, self.state)
        public = {k: self.state.get(k) for k in ('status', 'latest_sha', 'online_sha', 'previous_sha',
                  'last_checked_at', 'last_attempted_at', 'last_deployed_at', 'last_error', 'rollback', 'risk_categories')}
        public.update(version=1, repository=REPOSITORY, observed_at=stamp())
        atomic_json(self.root / 'status.json', public, 0o644)

    def event(self, code, commit=None):
        if code not in STATES | ERRORS:
            code = 'verification_failed'
        entry = {'at': stamp(), 'event': code, 'sha': commit if isinstance(commit, str) and SHA.fullmatch(commit) else None}
        path = self.root / 'deploy.jsonl'
        if path.exists() and path.stat().st_size > 1_000_000:
            for i in (2, 1):
                old = path.with_name('deploy.jsonl.' + str(i))
                if old.exists():
                    os.replace(old, path.with_name('deploy.jsonl.' + str(i + 1)))
            os.replace(path, path.with_name('deploy.jsonl.1'))
        with open(path, 'a', encoding='utf-8') as handle:
            os.chmod(path, 0o600)
            handle.write(json.dumps(entry) + '\n')

    def fail(self, commit, code, *, status='failed'):
        self.state.setdefault('failed', {})[commit] = {'code': code, 'at': stamp(), 'status': status}
        self.state.update(status=status, last_error=code)
        self.save()
        self.event(code, commit)

    def cleanup(self, active, previous, prepared=None):
        try:
            self.host.prune(active, previous, prepared)
        except OSError:
            # Housekeeping cannot turn a healthy deployment into a failed SHA.
            self.event('cleanup_failed')

    def rollback(self, transaction, reason):
        previous, target = transaction['previous'], transaction['target']
        self.host.activate(previous)
        success = self.host.healthy(previous)
        self.state['online_sha'] = previous
        self.state['rollback'] = 'succeeded' if success else 'failed'
        self.state.pop('transaction', None)
        if not success:
            self.host.hold()
        self.fail(target, reason if success else 'rollback_failed', status='rolled_back' if success else 'rollback_failed')
        self.host.end_switch()

    def cycle(self):
        with lock(self.root / 'deploy.lock') as acquired:
            if not acquired:
                return 'duplicate_check_skipped'
            # Read state only after acquiring the lease; another manual process
            # may have completed between constructing this object and running it.
            self.state = json.loads(self.state_path.read_text())
            # No retained candidate process is resumed. A durable transaction
            # left by a crash is rolled back before any worker can start.
            transaction = self.state.get('transaction') or self.host.transition()
            if transaction:
                with self.host.publication_lock() as held:
                    if not held or self.host.worker_busy():
                        return 'waiting_for_worker'
                    current = self.host.current()
                    if current not in (transaction['target'], transaction['previous']):
                        self.host.hold()
                        self.state.update(status='blocked', last_error='external_release_change')
                        self.save()
                        return 'blocked'
                    self.rollback(transaction, 'interrupted')
                    return self.state['status']
            if self.host.is_held():
                self.state.update(status='rollback_failed', last_error='rollback_failed')
                self.save()
                return 'rollback_failed'
            current = self.host.current()
            if current != self.state.get('online_sha'):
                self.state.update(status='blocked', last_error='external_release_change')
                self.save()
                return 'blocked'
            self.state['last_checked_at'] = stamp()
            try:
                latest, etag = self.github.latest(self.state.get('etag'))
            except DeployError as error:
                self.state.update(status='check_failed', last_error=error.code)
                self.save()
                self.event(error.code)
                return 'check_failed'
            latest = latest or self.state.get('latest_sha')
            if not isinstance(latest, str) or not SHA.fullmatch(latest):
                raise DeployError('github_unavailable')
            self.state.update(latest_sha=latest, etag=etag)
            if latest == current:
                self.state.update(status='idle', last_error=None, pending=None)
                self.save()
                return 'idle'
            if latest in self.state.get('failed', {}):
                failure = self.state['failed'][latest]
                status = failure.get('status', 'failed')
                self.state.update(status=status, last_error=failure['code'])
                self.save()
                self.cleanup(current, self.state.get('previous_sha'))
                return status
            pending = self.state.get('pending') or {}
            if pending.get('sha') != latest:
                pending = {'sha': latest, 'since': self.clock()}
                self.state.update(pending=pending, status='debouncing', last_error=None, risk_categories=[])
                self.save()
                return 'debouncing'
            if self.clock() - pending['since'] < self.cfg.get('stable_seconds', 120):
                return 'debouncing'
            try:
                if not pending.get('prepared'):
                    if self.host.worker_busy():
                        self.state['status'] = 'waiting_for_worker'
                        self.save()
                        return 'waiting_for_worker'
                    self.state.update(status='validating', last_attempted_at=stamp())
                    self.save()
                    self.cleanup(current, self.state.get('previous_sha'))
                    cfg_hash = self.host.config_hash()
                    risks = self.host.prepare(latest, self.github.archive(latest), current)
                    if risks:
                        self.state['risk_categories'] = risks
                        self.fail(latest, 'protected_change', status='manual_review_required')
                        return 'manual_review_required'
                    pending.update(prepared=True, config_hash=cfg_hash)
                    self.save()
                with self.host.publication_lock() as held:
                    if not held or self.host.worker_busy():
                        self.state['status'] = 'waiting_for_worker'
                        self.save()
                        return 'waiting_for_worker'
                    # Detect concurrent manual deploys and edits to actual config.
                    if self.host.current() != current:
                        raise DeployError('external_release_change')
                    if self.host.config_hash() != pending['config_hash']:
                        raise DeployError('configuration_changed')
                    newest, _ = self.github.latest()  # no cached 304 at the switch boundary
                    if newest != latest:
                        self.state.update(status='superseded', latest_sha=newest, pending=None)
                        self.save()
                        return 'superseded'
                    transaction = {'previous': current, 'target': latest, 'started_at': stamp()}
                    self.state['transaction'] = transaction
                    self.save()  # fsync journal BEFORE the atomic pointer change
                    self.host.begin_switch(transaction)  # worker blocks after a process crash
                    self.host.activate(latest)
                    if not self.host.healthy(latest):
                        self.rollback(transaction, 'post_health_failed')
                        return self.state['status']
                    self.state.update(online_sha=latest, previous_sha=current, status='deployed',
                                      last_deployed_at=stamp(), last_error=None, rollback='not_needed', pending=None)
                    self.state.pop('transaction', None)
                    self.save()
                    self.host.end_switch()
                    self.event('deployed', latest)
                    self.cleanup(latest, current)
                    return 'deployed'
            except Exception as error:
                code = error.code if isinstance(error, DeployError) else 'verification_failed'
                if self.state.get('transaction'):
                    # Leave durable recovery to the next invocation if a switch
                    # cannot be safely completed in this process.
                    self.state.update(status='interrupted', last_error=code)
                    self.save()
                else:
                    self.fail(latest, code)
                    self.cleanup(current, self.state.get('previous_sha'))
                return self.state['status']


def settings(path):
    cfg = json.loads(Path(path).read_text())
    if cfg.get('repository') != REPOSITORY or cfg.get('branch') != 'main':
        raise DeployError('configuration_invalid')
    expected = {'release_root': '/opt/xautoposter-deploy', 'state_root': '/var/lib/xautoposter-deploy',
                'production_config': '/var/lib/xautoposter/config/settings.json',
                'release_lock': '/var/lib/xautoposter/release.lock',
                'hourly_lock': '/var/lib/xautoposter/hourly.lock'}
    if any(cfg.get(k) != v for k, v in expected.items()) or cfg.get('github_read_access_approved') is not True:
        raise DeployError('configuration_invalid')
    return cfg


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--settings', default='/etc/xautoposter-deploy/settings.json')
    args = parser.parse_args()
    try:
        cfg = settings(args.settings)
        credential = Path(os.environ.get('CREDENTIALS_DIRECTORY', '/nonexistent')) / 'github-read-token'
        if not credential.is_file() or credential.stat().st_mode & 0o077:
            raise DeployError('credentials_missing')
        token = credential.read_text().strip()
        if not token or '\n' in token:
            raise DeployError('credentials_missing')
        result = Controller(cfg, GitHub(token)).cycle()
        print(json.dumps({'status': result}))
        return 1 if result in ('failed', 'rollback_failed', 'check_failed', 'blocked', 'manual_review_required') else 0
    except Exception as error:
        code = error.code if isinstance(error, DeployError) else 'configuration_invalid'
        print(json.dumps({'status': 'failed', 'reason': code}))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
