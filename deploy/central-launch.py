"""Administrator-installed lane entrypoint; never import the candidate as root.

Install as /usr/local/lib/xautoposter-central/launch.py, root owned and not
writable by the worker. Business/publisher share the original deploy lock;
management resolves each bounded tick independently to avoid a release deadlock.
"""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import time

ROOT = Path('/opt/xautoposter-deploy')
LOCK = Path('/var/lib/xautoposter/release.lock')
SOURCE_LIMIT = 50_000_000
SHA = re.compile(r'[0-9a-f]{40}')


def protected(path, *, owner_uid=0, regular=False):
    for entry in (path, *path.parents):
        info=entry.lstat()
        if (stat.S_ISLNK(info.st_mode) or info.st_uid!=owner_uid or info.st_mode&0o022
                or entry==path and regular and not stat.S_ISREG(info.st_mode)):
            raise ValueError('release_path_untrusted')


def source_manifest(source, *, owner_uid=0):
    protected(source,owner_uid=owner_uid)
    result,total={},0
    for path in sorted(source.rglob('*')):
        if '__pycache__' in path.parts or path.name.endswith('.pyc'):
            continue
        info=path.lstat()
        if info.st_uid!=owner_uid or info.st_mode&0o022 or stat.S_ISLNK(info.st_mode):
            raise ValueError('release_source_untrusted')
        if stat.S_ISREG(info.st_mode):
            total+=info.st_size
            if total>SOURCE_LIMIT or len(result)>=4000 or info.st_size>8_000_000:
                raise ValueError('release_source_limit')
            result[path.relative_to(source).as_posix()]=hashlib.sha256(path.read_bytes()).hexdigest()
        elif not stat.S_ISDIR(info.st_mode):
            raise ValueError('release_source_untrusted')
    return result


def resolve_release(root=ROOT, *, owner_uid=0, allow_recovery=False):
    protected(root,owner_uid=owner_uid)
    if not allow_recovery and ((root/'HOLD').exists() or (root/'transition.json').exists()):
        raise ValueError('deployment_recovery_pending')
    pointer=root/'current'
    if not pointer.is_symlink():
        raise ValueError('release_unverified')
    target=pointer.resolve(strict=True)
    if target.parent!=(root/'releases').resolve() or not SHA.fullmatch(target.name):
        raise ValueError('release_unverified')
    marker=target/'verified.json'
    protected(marker,owner_uid=owner_uid,regular=True)
    if marker.stat().st_size>500_000:
        raise ValueError('release_unverified')
    value=json.loads(marker.read_text())
    if value.get('sha')!=target.name or value.get('source_manifest')!=source_manifest(target/'source',owner_uid=owner_uid):
        raise ValueError('release_source_changed')
    python=target/'venv/bin/python'
    protected(python.parent,owner_uid=owner_uid)
    protected(python.resolve(strict=True),owner_uid=owner_uid,regular=True)
    if not os.access(python,os.X_OK):
        raise ValueError('release_runtime_unavailable')
    return target


def command(release,lane,*,tick=False):
    if lane not in ('business','publisher','management'):
        raise ValueError('invalid_lane')
    return [str(release/'venv/bin/python'),'-P','-m','xautoposter.central_worker',
            'tick' if tick else 'serve','--lane',lane,'--execute-jobs','--poll-seconds','2',
            '--config','/var/lib/xautoposter/config/settings.json',
            '--applied-config','/var/lib/xautoposter/config/central.json']


def environment(release,values=None):
    result=dict(os.environ if values is None else values)
    credentials = result.get('CREDENTIALS_DIRECTORY')
    read_token = None
    postbox_target = None
    if credentials:
        path = Path(credentials) / 'postbox-github-read-token'
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 4096:
            raise ValueError('postbox_read_credential_unavailable')
        read_token = path.read_text().strip()
        if not read_token or any(c.isspace() for c in read_token):
            raise ValueError('postbox_read_credential_unavailable')
        target_path = Path(credentials) / 'postbox-target'
        if target_path.is_symlink() or not target_path.is_file() or target_path.stat().st_size > 1024:
            raise ValueError('postbox_target_unavailable')
        target = json.loads(target_path.read_text())
        if (not isinstance(target,dict) or set(target)!={'account_id','channel_id'}
                or any(not isinstance(v,str) or not re.fullmatch('[A-Za-z0-9_@.:-]{1,160}',v)
                       for v in target.values())):
            raise ValueError('postbox_target_unavailable')
        postbox_target=json.dumps(target,sort_keys=True,separators=(',',':'))
    # A fixed root broker credential must never become a business environment.
    for key in tuple(result):
        if key.startswith(('CENTRAL_MANAGER_','CENTRAL_RELEASE_','CENTRAL_BACKUP_','CENTRAL_VERIFY_',
                           'CENTRAL_CREDENTIAL_','CENTRAL_CREDENTIALS_')) or key in (
                'GITHUB_TOKEN','GH_TOKEN','GITHUB_POSTBOX_READ_TOKEN','GITHUB_POSTBOX_WRITE_TOKEN',
                'CENTRAL_POSTBOX_TARGET_JSON',
                'CREDENTIALS_DIRECTORY','PYTHONHOME','PYTHONSTARTUP','PYTHONINSPECT'):
            result.pop(key,None)
    result.update(PYTHONPATH=str(release/'source'),PYTHONDONTWRITEBYTECODE='1',PYTHONSAFEPATH='1',
                  CENTRAL_RUNTIME_SHA=release.name,CENTRAL_MANAGER_SOCKET='/run/x-central-manager/control.sock')
    if read_token:
        result['GITHUB_POSTBOX_READ_TOKEN'] = read_token
        result['CENTRAL_POSTBOX_TARGET_JSON'] = postbox_target
    return result


def launch_once(lane,*,root=ROOT,owner_uid=0,runner=subprocess.run):
    if lane!='management':
        raise ValueError('management_tick_required')
    release=resolve_release(root,owner_uid=owner_uid)
    return runner(command(release,lane,tick=True),env=environment(release),check=False).returncode


def main(argv=None):
    parser=argparse.ArgumentParser()
    parser.add_argument('--lane',required=True,choices=('business','publisher','management'))
    args=parser.parse_args(argv)
    if os.geteuid()==0:
        parser.error('Business lanes must run as the separately installed unprivileged account')
    if args.lane=='management':
        stopped=[False]
        for sig in (signal.SIGINT,signal.SIGTERM):
            signal.signal(sig,lambda *_:stopped.__setitem__(0,True))
        while not stopped[0]:
            try:
                launch_once(args.lane)
            except (OSError,ValueError):
                print(json.dumps({'state':'unavailable','error':'release_unverified'}),flush=True)
            if not stopped[0]:
                time.sleep(2)
        return 0
    # The installer creates this same stable inode; never replace it at runtime.
    fd=os.open(LOCK,os.O_RDONLY|os.O_NOFOLLOW)
    try:
        fcntl.flock(fd,fcntl.LOCK_SH)
        release=resolve_release()
        os.set_inheritable(fd,True)
        os.execve(str(release/'venv/bin/python'),command(release,args.lane),environment(release))
    finally:
        os.close(fd)


if __name__=='__main__':
    raise SystemExit(main())
