"""No SSH, GitHub, publishing, AI, DB or systemd side effects; Linux filesystem fixtures only."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

if os.name != 'posix':
    raise unittest.SkipTest('Linux host deployment only; production app remains cross-platform')

ROOT = Path(__file__).resolve().parents[1]


def module(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'deploy/autodeploy' / (name + '.py'))
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


C, W, R = module('controller'), module('worker'), module('status_relay')
A, B, D = 'a' * 40, 'b' * 40, 'd' * 40


class Crash(BaseException):
    pass


class FakeGitHub:
    def __init__(self):
        self.head, self.latest_calls, self.downloads, self.download_error = B, 0, [], False
        self.on_fresh_read = None

    def latest(self, etag=None):
        self.latest_calls += 1
        if etag is None and self.on_fresh_read:
            self.on_fresh_read()
        return self.head, 'fixture-etag'

    def archive(self, sha):
        self.downloads.append(sha)
        if self.download_error:
            raise C.DeployError('download_failed')
        return b'fixture-only'


class FakeHost:
    def __init__(self, cfg):
        self.cfg, self.active, self.previous = cfg, A, None
        self.prepared, self.activations, self.health_calls = [], [], []
        self.prepare_error, self.health_failures, self.risks = False, set(), []
        self.busy, self.busy_after_prepare, self.crash, self.holding = False, False, False, False
        self.marker, self.pruned = None, []

    def current(self):
        return self.active

    def transition(self):
        return self.marker

    def begin_switch(self, value):
        self.marker = value

    def end_switch(self):
        self.marker = None

    def config_hash(self):
        return C.file_hash(self.cfg['production_config'])

    def worker_busy(self):
        return self.busy

    def prepare(self, commit, data, previous):
        self.prepared.append(commit)
        if self.prepare_error:
            raise C.DeployError('verification_failed')
        self.busy = self.busy_after_prepare
        return self.risks

    def activate(self, sha):
        self.active = sha
        self.activations.append(sha)
        if self.crash:
            self.crash = False
            raise Crash()

    def healthy(self, sha):
        self.health_calls.append(sha)
        return sha not in self.health_failures

    def is_held(self):
        return self.holding

    def hold(self):
        self.holding = True

    def prune(self, *args):
        self.pruned.append(args)

    @contextlib.contextmanager
    def publication_lock(self):
        with C.lock(self.cfg['release_lock']) as held:
            if not held:
                yield False
                return
            with C.lock(self.cfg['hourly_lock']) as second:
                yield second


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.config = self.root / 'settings.json'
        self.original = b'{"production": "kept byte for byte", "ai": {"budget_limits_enabled": false}}'
        self.config.write_bytes(self.original)
        self.cfg = {'state_root': str(self.root), 'production_config': str(self.config),
                    'release_lock': str(self.root / 'release.lock'), 'hourly_lock': str(self.root / 'hourly.lock'),
                    'stable_seconds': 120}
        C.atomic_json(self.root / 'state.json', {'online_sha': A, 'latest_sha': A, 'status': 'idle', 'failed': {}})
        self.gh, self.host, self.now = FakeGitHub(), FakeHost(self.cfg), 0
        self.app = C.Controller(self.cfg, self.gh, self.host, clock=lambda: self.now)

    def tearDown(self):
        self.assertEqual(self.config.read_bytes(), self.original)
        self.tmp.cleanup()

    def mature(self):
        self.assertEqual(self.app.cycle(), 'debouncing')
        self.now += 120
        return self.app.cycle()

    def test_normal_update_and_unchanged_head_skip_install_tests_restart(self):
        self.assertEqual(self.mature(), 'deployed')
        self.assertEqual(self.host.active, B)
        self.assertEqual(self.host.activations, [B])
        self.assertIsNone(self.host.marker)
        self.assertEqual(self.app.cycle(), 'idle')
        self.assertEqual(self.gh.downloads, [B])
        self.assertEqual(self.host.prepared, [B])
        self.assertEqual(self.host.health_calls, [B])
        self.assertEqual(self.host.pruned, [(A, None, None), (B, A, None)])

    def test_test_failure_keeps_old_release_and_never_retries_same_commit(self):
        self.host.prepare_error = True
        self.assertEqual(self.mature(), 'failed')
        self.assertEqual(self.app.cycle(), 'failed')
        self.assertEqual(self.host.active, A)
        self.assertEqual(self.gh.downloads, [B])
        self.assertEqual(self.host.activations, [])

    def test_download_failure_does_not_run_verifier_or_repeat_download(self):
        self.gh.download_error = True
        self.assertEqual(self.mature(), 'failed')
        self.assertEqual(self.app.cycle(), 'failed')
        self.assertEqual(self.host.prepared, [])
        self.assertEqual(self.gh.downloads, [B])

    def test_consecutive_commits_debounce_to_latest(self):
        self.assertEqual(self.app.cycle(), 'debouncing')
        self.now = 60
        self.gh.head = D
        self.assertEqual(self.app.cycle(), 'debouncing')
        self.now = 180
        self.assertEqual(self.app.cycle(), 'deployed')
        self.assertEqual(self.gh.downloads, [D])

    def test_new_commit_during_validation_is_not_replaced_by_old_prepared_candidate(self):
        self.app.cycle()
        self.now = 120
        self.gh.on_fresh_read = lambda: setattr(self.gh, 'head', D)
        self.assertEqual(self.app.cycle(), 'superseded')
        self.assertEqual(self.host.active, A)
        self.assertEqual(self.host.activations, [])

    def test_duplicate_trigger_uses_one_deploy_lease(self):
        with C.lock(self.root / 'deploy.lock') as held:
            self.assertTrue(held)
            self.assertEqual(self.app.cycle(), 'duplicate_check_skipped')
        self.assertEqual(self.gh.latest_calls, 0)

    def test_running_worker_defers_heavy_validation(self):
        self.host.busy = True
        self.assertEqual(self.mature(), 'waiting_for_worker')
        self.assertEqual(self.gh.downloads, [])
        self.host.busy = False
        self.assertEqual(self.app.cycle(), 'deployed')

    def test_worker_starts_during_validation_wait_without_retesting(self):
        self.host.busy_after_prepare = True
        self.assertEqual(self.mature(), 'waiting_for_worker')
        self.host.busy = False
        self.assertEqual(self.app.cycle(), 'deployed')
        self.assertEqual(self.host.prepared, [B])
        self.assertEqual(self.gh.downloads, [B])

    def test_legacy_hourly_lock_also_blocks_switch(self):
        self.app.cycle()
        self.now = 120
        with C.lock(self.cfg['hourly_lock']) as held:
            self.assertTrue(held)
            self.assertEqual(self.app.cycle(), 'waiting_for_worker')
        self.assertEqual(self.app.cycle(), 'deployed')
        self.assertEqual(self.host.prepared, [B])

    def test_crash_after_switch_blocks_worker_and_next_check_rolls_back(self):
        self.app.cycle()
        self.now = 120
        self.host.crash = True
        with self.assertRaises(Crash):
            self.app.cycle()
        self.assertEqual(self.host.active, B)
        self.assertIsNotNone(self.host.marker)
        fresh = C.Controller(self.cfg, self.gh, self.host, clock=lambda: self.now)
        self.assertEqual(fresh.cycle(), 'rolled_back')
        self.assertEqual(self.host.active, A)
        self.assertEqual(fresh.cycle(), 'rolled_back')
        self.assertEqual(self.gh.downloads, [B])

    def test_marker_recovery_after_journal_committed_but_marker_not_removed(self):
        self.mature()
        self.host.marker = {'previous': A, 'target': B}
        self.assertEqual(self.app.cycle(), 'rolled_back')
        self.assertEqual(self.host.active, A)

    def test_health_failure_rolls_back_without_touching_config_or_publishing(self):
        self.host.health_failures = {B}
        self.assertEqual(self.mature(), 'rolled_back')
        self.assertEqual(self.host.activations, [B, A])
        self.assertEqual(self.host.health_calls, [B, A])
        self.assertEqual(self.app.state['rollback'], 'succeeded')

    def test_failed_rollback_holds_future_publishing_and_is_not_retried(self):
        self.host.health_failures = {A, B}
        self.assertEqual(self.mature(), 'rollback_failed')
        self.assertTrue(self.host.holding)
        self.assertEqual(self.app.cycle(), 'rollback_failed')
        self.gh.head = D
        self.assertEqual(self.app.cycle(), 'rollback_failed')
        self.assertEqual(self.host.health_calls, [B, A])

    def test_config_change_while_waiting_prevents_switch(self):
        self.host.busy_after_prepare = True
        self.mature()
        self.config.write_bytes(b'{"new": "operator change"}')
        self.host.busy = False
        self.assertEqual(self.app.cycle(), 'failed')
        self.assertEqual(self.app.state['last_error'], 'configuration_changed')
        self.assertEqual(self.host.active, A)
        self.assertEqual(self.config.read_bytes(), b'{"new": "operator change"}')
        self.config.write_bytes(self.original)

    def test_external_deploy_is_never_overwritten(self):
        self.host.active = D
        self.assertEqual(self.app.cycle(), 'blocked')
        self.assertEqual(self.host.activations, [])

    def test_high_risk_change_requires_manual_review_and_same_commit_is_not_retested(self):
        self.host.risks = ['database_change']
        self.assertEqual(self.mature(), 'manual_review_required')
        self.assertEqual(self.app.cycle(), 'manual_review_required')
        self.assertEqual(self.host.activations, [])

    def test_structured_log_cannot_leak_exception_text(self):
        self.host.prepare = lambda *args: (_ for _ in ()).throw(ValueError('postgres://user:secret@host and sk-not-real'))
        self.assertEqual(self.mature(), 'failed')
        self.assertNotIn('secret', (self.root / 'deploy.jsonl').read_text())
        self.assertNotIn('postgres', (self.root / 'status.json').read_text())

    def test_housekeeping_failure_cannot_reclassify_healthy_deployment(self):
        self.host.prune = lambda *args: (_ for _ in ()).throw(OSError('private path'))
        self.assertEqual(self.mature(), 'deployed')
        self.assertEqual(self.app.cycle(), 'idle')
        self.assertNotIn(B, self.app.state['failed'])
        self.assertNotIn('private path', (self.root / 'deploy.jsonl').read_text())

    def test_check_failure_records_fixed_reason_and_preserves_old_release(self):
        self.gh.latest = lambda *args: (_ for _ in ()).throw(C.DeployError('github_unavailable'))
        self.assertEqual(self.app.cycle(), 'check_failed')
        self.assertEqual(self.host.active, A)
        self.assertEqual(self.gh.downloads, [])


def archive_files(files, *, kind=None):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode='w:gz') as tar:
        for name, value in files.items():
            member = tarfile.TarInfo(name)
            data = value.encode()
            member.size = len(data)
            if kind:
                member.type, member.linkname, member.size = kind, '/etc/passwd', 0
            tar.addfile(member, io.BytesIO(data))
    return stream.getvalue()


class ArchiveAndPolicyTests(unittest.TestCase):
    def test_traversal_symlinks_and_devices_fail_closed(self):
        for name, kind in [('repo/../../outside', None), ('/absolute', None),
                           ('repo/file', tarfile.SYMTYPE), ('repo/file', tarfile.LNKTYPE),
                           ('repo/file', tarfile.CHRTYPE)]:
            with self.subTest(name=name, kind=kind), tempfile.TemporaryDirectory() as path:
                with self.assertRaises(C.DeployError):
                    C.extract_archive(archive_files({name: 'test'}, kind=kind), Path(path) / 'source')

    def test_ordinary_archive_is_pinned_to_one_prefix_and_required_files(self):
        files = {'repo/xautoposter/__init__.py': '', 'repo/deploy/hourly.py': 'pass',
                 'repo/requirements.txt': 'pinned==1', 'repo/config/settings.json': '{}'}
        with tempfile.TemporaryDirectory() as path:
            result = C.extract_archive(archive_files(files), Path(path) / 'source')
            self.assertIn('deploy/hourly.py', result)
        files['other/file'] = 'extra'
        with tempfile.TemporaryDirectory() as path, self.assertRaises(C.DeployError):
            C.extract_archive(archive_files(files), Path(path) / 'source')

    def test_directory_entries_also_count_toward_archive_expansion_limit(self):
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode='w:gz') as tar:
            for index in range(4001):
                member = tarfile.TarInfo('repo/dir' + str(index))
                member.type = tarfile.DIRTYPE
                tar.addfile(member)
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / 'source'
            with self.assertRaises(C.DeployError):
                C.extract_archive(stream.getvalue(), destination)
            self.assertFalse((destination / 'dir4000').exists())

    def test_runtime_security_database_config_and_dependency_changes_are_flagged(self):
        for name, category in [('requirements.txt', 'dependency_change'), ('sql/migrate.sql', 'database_change'),
                               ('config/settings.json', 'production_config_change'),
                               ('deploy/anything.py', 'deployment_control_change'),
                               ('xautoposter/security.py', 'credential_or_permission_change')]:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as path:
                target = Path(path) / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text('ordinary')
                self.assertIn(category, C.risk_categories({name: 'old'}, {name: 'new'}, Path(path)))

    def test_ddl_in_new_runtime_file_is_flagged_but_mock_sql_in_tests_is_not(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ('xautoposter/new.py', 'tests/new.py'):
                (root / name).parent.mkdir(exist_ok=True)
                (root / name).write_text("SQL = 'ALTER TABLE posts ADD thing int'")
            self.assertEqual(C.risk_categories({}, {'xautoposter/new.py': 'new'}, root), ['database_change'])
            self.assertEqual(C.risk_categories({}, {'tests/new.py': 'new'}, root), [])

    def test_worker_rejects_incomplete_switch_and_holds(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for marker in ('transition.json', 'HOLD'):
                (root / marker).touch()
                with self.assertRaises(ValueError):
                    W.resolve_release(root)
                (root / marker).unlink()

    def test_polling_and_sandbox_have_no_live_publish_or_ai_entry_point(self):
        text = (ROOT / 'deploy/autodeploy/controller.py').read_text()
        self.assertNotIn('OPENAI_API_KEY', text)
        self.assertNotIn('BUFFER_API_KEY', text)
        self.assertNotIn('pip install', text)
        self.assertNotIn('systemctl restart', text)
        self.assertIn('PrivateNetwork=yes', text)
        self.assertIn('User=xautoposter-verify', text)
        self.assertNotIn('cloudflare', text.lower())

    def test_mobile_relay_whitelists_only_status_without_secrets(self):
        safe = R.sanitize({'version': 1, 'status': 'deployed', 'online_sha': B,
                           'latest_sha': 'postgres://secret', 'last_error': 'raw private text',
                           'observed_at': '2026-10-16T00:00:00Z', 'token': 'private-key'})
        self.assertEqual(safe['online_sha'], B)
        self.assertIsNone(safe['latest_sha'])
        self.assertIsNone(safe['last_error'])
        self.assertNotIn('private', json.dumps(safe))


class RealHostBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = {'release_root': str(self.root / 'deploy'), 'state_root': str(self.root / 'state'),
                    'production_config': str(self.root / 'production.json')}
        self.original = b'{"ai":{"budget_limits_enabled":false}}'
        Path(self.cfg['production_config']).write_bytes(self.original)
        self.host = C.Host(self.cfg)
        (self.host.base / 'staging').mkdir(parents=True)
        self.files = {'repo/xautoposter/__init__.py': '', 'repo/deploy/hourly.py': 'pass',
                      'repo/requirements.txt': 'pinned==1', 'repo/config/settings.json': '{}'}
        previous = self.host.release(A)
        previous.mkdir(parents=True)
        sources = C.extract_archive(archive_files(self.files), previous / 'source')
        (previous / 'venv/bin').mkdir(parents=True)
        (previous / 'venv/bin/python').write_text('not executable fixture')
        C.atomic_json(previous / 'verified.json', {'sha': A, 'source_manifest': sources})
        self.ownership = patch.object(self.host, '_ownership', lambda *args: None)
        self.ownership.start()

    def tearDown(self):
        self.assertEqual(Path(self.cfg['production_config']).read_bytes(), self.original)
        self.ownership.stop()
        self.tmp.cleanup()

    def test_real_prepare_checks_immutable_source_and_environment(self):
        self.files['repo/xautoposter/new.py'] = 'x = 1'
        with patch.object(self.host, 'sandbox', return_value=True) as sandbox:
            self.assertEqual(self.host.prepare(B, archive_files(self.files), A), [])
        self.assertEqual(sandbox.call_count, 1)
        self.assertTrue((self.host.release(B) / 'verified.json').is_file())
        self.assertEqual(json.loads(self.host.snapshot_config(B).read_text()), json.loads(self.original))

    def test_source_or_dependency_mutation_during_mock_tests_is_rejected(self):
        for relative in ('source/xautoposter/__init__.py', 'venv/bin/python'):
            with self.subTest(relative=relative):
                def mutate(*args, **kwargs):
                    (self.host.base / 'staging' / B / relative).write_text('changed by test')
                    return True
                with patch.object(self.host, 'sandbox', side_effect=mutate), self.assertRaises(C.DeployError):
                    self.host.prepare(B, archive_files(self.files), A)
                self.assertFalse(self.host.release(B).exists())

    def test_dependency_change_never_invokes_verifier_or_installation(self):
        self.files['repo/requirements.txt'] = 'new-package==2'
        with patch.object(self.host, 'sandbox') as sandbox:
            self.assertEqual(self.host.prepare(B, archive_files(self.files), A), ['dependency_change'])
        sandbox.assert_not_called()

    def test_secret_in_config_is_not_copied_to_verification_snapshot(self):
        config = Path(self.cfg['production_config'])
        config.write_text('{"api_key":"private-fixture"}')
        with self.assertRaises(C.DeployError):
            self.host.snapshot_config(B)
        self.assertFalse((self.host.state_root / 'config-check' / B / 'settings.json').exists())
        config.write_bytes(self.original)

    def test_cleanup_keeps_only_current_previous_and_prepared_versions(self):
        for sha in (B, D):
            self.host.release(sha).mkdir()
            (self.host.base / 'staging' / sha).mkdir()
        self.host.prune(A, B)
        self.assertTrue(self.host.release(A).exists())
        self.assertTrue(self.host.release(B).exists())
        self.assertFalse(self.host.release(D).exists())
        self.assertFalse((self.host.base / 'staging' / D).exists())


class TransportAndRelayTests(unittest.TestCase):
    def test_archive_redirect_does_not_forward_authorization_to_codeload(self):
        requests = []
        data = io.BytesIO(b'archive-fixture')
        data.headers = {}
        def open_fixture(request, **kwargs):
            requests.append(request)
            if len(requests) == 1:
                raise HTTPError(request.full_url, 302, 'fixture',
                                {'Location': 'https://codeload.github.com/' + C.REPOSITORY + '/legacy.tar.gz/' + B}, None)
            return data
        github = C.GitHub('private-test-token')
        with patch.object(github.opener, 'open', side_effect=open_fixture):
            self.assertEqual(github.archive(B), b'archive-fixture')
        self.assertEqual(requests[0].get_header('Authorization'), 'Bearer private-test-token')
        self.assertIsNone(requests[1].get_header('Authorization'))

    def test_redirect_to_another_host_or_repository_is_rejected_before_request(self):
        for target in ('https://example.com/leak', 'https://api.github.com/repos/another/repo/tarball/' + B):
            github = C.GitHub('private-test-token')
            with patch.object(github.opener, 'open', side_effect=HTTPError(C.API, 302, 'fixture', {'Location': target}, None)) as opened:
                with self.assertRaises(C.DeployError):
                    github.archive(B)
                self.assertEqual(opened.call_count, 1)

    def test_non_main_response_and_unsafe_configuration_are_rejected(self):
        github = C.GitHub('fixture')
        with patch.object(github, 'get', return_value=(json.dumps({'name': 'develop', 'commit': {'sha': B}}), None)):
            with self.assertRaises(C.DeployError):
                github.latest()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'settings.json'
            cfg = json.loads((ROOT / 'deploy/autodeploy/settings.example.json').read_text())
            cfg.update(branch='develop', github_read_access_approved=True)
            path.write_text(json.dumps(cfg))
            with self.assertRaises(C.DeployError):
                C.settings(path)

    def test_status_relay_uses_existing_events_insert_only_and_clears_secret_environment(self):
        calls = []
        class Connection:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def execute(self, sql, params=None):
                calls.append((sql, params))
        fixture = json.dumps({'version': 1, 'status': 'deployed', 'online_sha': B, 'token': 'must-not-relay'})
        psycopg = SimpleNamespace(connect=lambda *args, **kwargs: Connection())
        with patch.dict(os.environ, {'DATABASE_URL': 'fixture-not-a-real-dsn', 'OPENAI_API_KEY': 'never-used'}, clear=True), patch.dict(sys.modules, {'psycopg': psycopg}), patch.object(R.Path, 'read_text', return_value=fixture):
            self.assertEqual(R.main(), 0)
            self.assertNotIn('DATABASE_URL', os.environ)
            self.assertNotIn('OPENAI_API_KEY', os.environ)
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[1][0].startswith('INSERT INTO xautoposter.events'))
        self.assertNotIn('must-not-relay', calls[1][1][-1])


class InstallerBoundaryTests(unittest.TestCase):
    def test_known_console_security_test_is_not_a_runtime_permission_change(self):
        self.assertEqual(C.risk_categories({}, {'cloud-console/tests/security.test.mjs': 'new'}, ROOT), [])
        for name in ('cloud-console/security.mjs', 'cloud-console/tests/security.helper.mjs',
                     'xautoposter/security.py', '.github/workflows/test.yml', '.env.example'):
            with self.subTest(name=name):
                self.assertIn('credential_or_permission_change', C.risk_categories({}, {name: 'new'}, ROOT))

    def test_audited_artifacts_are_preserved_and_other_changes_remain_visible(self):
        installer = module('install')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'main.py').write_text('pass\n')
            expected = C.manifest(root)
            (root / 'DEPLOYED_COMMIT').write_text(A + '\n')
            (root / 'reports').mkdir()
            (root / 'reports/discovery-assistant.html').write_text('report')
            before = C.manifest(root)
            with patch.object(installer, 'LEGACY', root):
                self.assertEqual(installer.legacy_manifest(A), expected)
                self.assertEqual(C.manifest(root), before)
                (root / 'main.py').write_text('changed\n')
                self.assertNotEqual(installer.legacy_manifest(A), expected)
                (root / 'reports/other.html').write_text('unreviewed')
                self.assertIn('reports/other.html', installer.legacy_manifest(A))

    def test_mismatched_marker_or_artifact_symlink_blocks_install(self):
        installer = module('install')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            marker = root / 'DEPLOYED_COMMIT'
            marker.write_text(B)
            with patch.object(installer, 'LEGACY', root):
                with self.assertRaisesRegex(ValueError, 'legacy_version_marker_mismatch'):
                    installer.legacy_manifest(A)
                marker.unlink()
                marker.symlink_to(root / 'missing')
                with self.assertRaisesRegex(ValueError, 'legacy_artifact_needs_review'):
                    installer.legacy_manifest(A)

    def test_default_inspection_does_not_write_or_reveal_config_or_git_diff(self):
        installer = module('install')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'config').mkdir()
            (root / 'config/settings.json').write_text('{"ai":{"budget_limits_enabled":false},"private":"must-not-print"}')
            def result(args):
                if 'rev-parse' in args:
                    return A
                if 'status' in args:
                    return ' M private-file\n?? private-other-file'
                if 'show' in args:
                    return 'inactive'
                return 'disabled'
            before = C.manifest(root)
            with patch.object(installer, 'LEGACY', root), patch.object(installer, 'STATE', root), patch.object(installer, 'RELEASES', root / 'releases'), patch.object(installer, 'command', side_effect=result):
                value = installer.inspect()
            self.assertEqual(value['online_sha'], A)
            self.assertEqual(value['uncommitted_entry_count'], 2)
            self.assertIs(value['budget_limits_enabled'], False)
            self.assertNotIn('private', json.dumps(value))
            self.assertEqual(C.manifest(root), before)

    def test_installation_requires_separate_persistent_access_and_host_approval(self):
        installer = module('install')
        for access, host in ((False, False), (False, True), (True, False)):
            args = SimpleNamespace(github_read_access_approved=access, host_changes_approved=host)
            with patch.object(installer.os, 'geteuid', return_value=0), self.assertRaisesRegex(ValueError, 'permission_confirmation_required'):
                installer.install(args)

    def test_existing_privileged_verifier_account_is_rejected(self):
        installer = module('install')
        worker = SimpleNamespace(pw_uid=100, pw_gid=100)
        verifier = SimpleNamespace(pw_name='xautoposter-verify', pw_uid=200, pw_gid=200, pw_shell='/usr/sbin/nologin')
        group = SimpleNamespace(gr_gid=0, gr_mem=['xautoposter-verify'])
        with patch.object(installer.pwd, 'getpwnam', side_effect=[verifier, worker]), patch.object(installer.grp, 'getgrall', return_value=[group]), self.assertRaisesRegex(ValueError, 'existing_verifier_account_needs_review'):
            installer.verifier_account()


if __name__ == '__main__':
    unittest.main()
