"""Operator-only first installation; inspect is read-only, apply never creates a token."""
import argparse
import grp
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from controller import GitHub, Host, SHA, atomic_json, extract_archive, manifest, lock, stamp  # noqa: E402

HERE = Path(__file__).resolve().parent
LEGACY = Path('/opt/xautoposter')
STATE = Path('/var/lib/xautoposter')
CONTROL = Path('/usr/local/lib/xautoposter-deploy')
DEPLOY_STATE = Path('/var/lib/xautoposter-deploy')
RELEASES = Path('/opt/xautoposter-deploy')
CONFIG = Path('/etc/xautoposter-deploy')
HELPERS = ('controller.py', 'worker.py', 'verify.py', 'relay-launch.py', 'status_relay.py')
INSTALL_FILES = HELPERS + ('install.py', 'settings.example.json', '20-safe-release.conf',
                           'x-autoposter-update.service', 'x-autoposter-update.timer')
IGNORED = {'.git', '.venv', '.venv-x-reader', '__pycache__', 'node_modules', '.wrangler'}


def command(args):
    return subprocess.run(args, capture_output=True, text=True, check=True, timeout=30).stdout.strip()


def legacy_manifest(baseline_sha):
    """Exclude only the two audited non-source artifacts; preserve them in place."""
    result = manifest(LEGACY, ignore=IGNORED)
    # The retired comment preview is historical data, never an executable entry point.
    for name in ('DEPLOYED_COMMIT', 'reports/discovery-assistant.html'):
        path = LEGACY / name
        if name not in result:
            continue
        if path.is_symlink() or not path.is_file():
            raise ValueError('legacy_artifact_needs_review')
        if name == 'DEPLOYED_COMMIT' and path.read_text().strip() != baseline_sha:
            raise ValueError('legacy_version_marker_mismatch')
        del result[name]
    return result


def inspect():
    result = {'legacy_source': str(LEGACY), 'source_exists': LEGACY.is_dir(),
              'production_config': str(STATE / 'config/settings.json'), 'online_sha': None,
              'auto_deploy_enabled': None, 'worker_state': 'unverified'}
    try:
        sha = command(['git', '-C', str(LEGACY), 'rev-parse', 'HEAD'])
        if SHA.fullmatch(sha):
            result['online_sha'] = sha
        result['uncommitted_entry_count'] = len(command(['git', '-C', str(LEGACY), 'status', '--porcelain', '--untracked-files=all']).splitlines())
    except Exception:
        result['source_identity'] = 'not_a_verified_git_checkout'
    try:
        cfg = json.loads((STATE / 'config/settings.json').read_text())
        value = cfg.get('ai', {}).get('budget_limits_enabled')
        result['budget_limits_enabled'] = value if type(value) is bool else None
    except Exception:
        result['budget_limits_enabled'] = None
    try:
        result['worker_state'] = command(['systemctl', 'show', 'x-autoposter.service', '-p', 'ActiveState', '--value'])
        result['posting_timer_enabled'] = command(['systemctl', 'is-enabled', 'x-autoposter.timer']) == 'enabled'
        result['auto_deploy_enabled'] = command(['systemctl', 'is-enabled', 'x-autoposter-update.timer']) == 'enabled'
    except Exception:
        pass
    try:
        if (RELEASES / 'current').is_symlink():
            sha = (RELEASES / 'current').resolve().name
            if SHA.fullmatch(sha):
                result['online_sha'] = sha
    except OSError:
        pass
    return result


def verifier_account():
    try:
        account = pwd.getpwnam('xautoposter-verify')
    except KeyError:
        command(['useradd', '--system', '--no-create-home', '--home-dir', '/nonexistent',
                 '--shell', '/usr/sbin/nologin', 'xautoposter-verify'])
        account = pwd.getpwnam('xautoposter-verify')
    worker = pwd.getpwnam('xautoposter')
    groups = {g.gr_gid for g in grp.getgrall() if account.pw_name in g.gr_mem}
    if (account.pw_uid in (0, worker.pw_uid) or account.pw_gid in (0, worker.pw_gid)
            or account.pw_shell not in ('/usr/sbin/nologin', '/bin/false')
            or groups - {account.pw_gid}):
        raise ValueError('existing_verifier_account_needs_review')
    return account


def install(args):
    if (os.geteuid() != 0 or not args.github_read_access_approved
            or not args.host_changes_approved):
        raise ValueError('permission_confirmation_required')
    if not SHA.fullmatch(args.baseline_sha or '') or not SHA.fullmatch(args.bootstrap_sha or ''):
        raise ValueError('exact_baseline_and_bootstrap_required')
    token_path = CONFIG / 'github-read-token'
    if (token_path.is_symlink() or not token_path.is_file() or token_path.stat().st_uid != 0
            or token_path.stat().st_mode & 0o077):
        raise ValueError('existing_private_read_credential_required')
    for directory in (CONFIG, DEPLOY_STATE, RELEASES, CONTROL):
        if directory.exists() and (directory.is_symlink() or directory.stat().st_uid != 0
                                   or directory.stat().st_mode & 0o022):
            raise ValueError('host_directory_permissions_need_review')
    # Acquire the same inode as any other invocation, before modifying host setup.
    DEPLOY_STATE.mkdir(mode=0o711, exist_ok=True)
    DEPLOY_STATE.chmod(0o711)
    with lock(DEPLOY_STATE / 'deploy.lock') as held:
        if not held:
            raise ValueError('another_deployment_running')
        if (DEPLOY_STATE / 'state.json').exists():
            raise ValueError('already_installed_inspect_instead')
        unit = Path('/etc/systemd/system/x-autoposter.service')
        dropins = unit.with_name('x-autoposter.service.d')
        if dropins.exists() and any(dropins.iterdir()):
            raise ValueError('existing_service_override_needs_review')
        github = GitHub(token_path.read_text().strip())
        latest, _ = github.latest()
        if latest != args.bootstrap_sha:
            raise ValueError('bootstrap_must_be_current_main')
        stage = DEPLOY_STATE / 'bootstrap-source'
        if stage.exists():
            shutil.rmtree(stage)
        extract_archive(github.archive(args.bootstrap_sha), stage)
        for name in INSTALL_FILES:
            if (HERE / name).read_bytes() != (stage / 'deploy/autodeploy' / name).read_bytes():
                raise ValueError('installer_does_not_match_approved_main')
        baseline = DEPLOY_STATE / 'baseline-source'
        if baseline.exists():
            shutil.rmtree(baseline)
        expected = extract_archive(github.archive(args.baseline_sha), baseline)
        actual = legacy_manifest(args.baseline_sha)
        if expected != actual:
            raise ValueError('live_source_differs_from_claimed_baseline')
        if unit.read_bytes() != (baseline / 'deploy/x-autoposter.service').read_bytes():
            raise ValueError('existing_service_customizations_need_review')
        cfg = json.loads((HERE / 'settings.example.json').read_text())
        cfg.update(github_read_access_approved=True, approved_bootstrap_sha=args.bootstrap_sha,
                   publish_status_to_existing_db=args.reuse_existing_status_channel)
        host = Host(cfg)
        with host.publication_lock() as acquired:
            if not acquired or host.worker_busy():
                raise ValueError('worker_busy_retry_when_idle')
            if legacy_manifest(args.baseline_sha) != expected:
                raise ValueError('live_source_changed_during_install')
            verifier_account()
            for directory in (RELEASES, RELEASES / 'releases', RELEASES / 'staging', CONTROL):
                directory.mkdir(mode=0o755, parents=True, exist_ok=True)
            # Lock files are never replaced: old and new processes share the inode.
            account = pwd.getpwnam('xautoposter')
            for name in ('release.lock', 'hourly.lock'):
                path = STATE / name
                path.touch(exist_ok=True)
                os.chown(path, account.pw_uid, account.pw_gid)
                path.chmod(0o600)
            for name in HELPERS:
                shutil.copyfile(HERE / name, CONTROL / name)
                (CONTROL / name).chmod(0o644)
            target = host.release(args.baseline_sha)
            if target.exists():
                shutil.rmtree(target)
            target.mkdir()
            shutil.copytree(baseline, target / 'source')
            shutil.copytree(LEGACY / '.venv', target / 'venv', symlinks=True)
            host.snapshot_config(args.baseline_sha)
            atomic_json(target / 'verified.json', {'sha': args.baseline_sha,
                        'source_manifest': expected, 'validated_at': stamp()}, 0o644)
            if not host.healthy(args.baseline_sha):
                raise ValueError('baseline_health_failed')
            atomic_json(CONFIG / 'settings.json', cfg)
            atomic_json(DEPLOY_STATE / 'state.json', {'version': 1, 'status': 'idle',
                        'online_sha': args.baseline_sha, 'latest_sha': args.bootstrap_sha,
                        'previous_sha': None, 'failed': {}, 'rollback': 'not_needed'})
            host.activate(args.baseline_sha)
            dropins.mkdir(exist_ok=True)
            shutil.copyfile(HERE / '20-safe-release.conf', dropins / '20-safe-release.conf')
            for name in ('x-autoposter-update.service', 'x-autoposter-update.timer'):
                shutil.copyfile(HERE / name, Path('/etc/systemd/system') / name)
            command(['systemctl', 'daemon-reload'])
            command(['systemd-analyze', 'verify', '/etc/systemd/system/x-autoposter-update.service',
                     '/etc/systemd/system/x-autoposter-update.timer'])
        if args.enable:
            command(['systemctl', 'enable', '--now', 'x-autoposter-update.timer'])
        return {'installed': True, 'auto_deploy_enabled': args.enable, 'online_sha': args.baseline_sha,
                'publishing_triggered': False, 'bootstrap_queued_for_independent_validation': args.bootstrap_sha}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--enable', action='store_true')
    parser.add_argument('--baseline-sha')
    parser.add_argument('--bootstrap-sha')
    parser.add_argument('--github-read-access-approved', action='store_true')
    parser.add_argument('--host-changes-approved', action='store_true')
    parser.add_argument('--reuse-existing-status-channel', action='store_true')
    args = parser.parse_args()
    try:
        if args.enable and not args.apply:
            raise ValueError('enable_requires_reviewed_installation')
        result = install(args) if args.apply else inspect()
        print(json.dumps(result, sort_keys=True))
        return 0
    except Exception as error:
        # Only fixed local codes; never subprocess command lines or remote bodies.
        safe = str(error) if isinstance(error, ValueError) and re.fullmatch('[a-z_]{3,80}', str(error)) else 'installation_failed'
        print(json.dumps({'installed': False, 'reason': safe}))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
