"""Stable worker entry point; pin a release while holding the shared release lock."""
import fcntl
import json
import os
from pathlib import Path
import re
import sys

ROOT = Path('/opt/xautoposter-deploy')
STATE = Path('/var/lib/xautoposter')


def resolve_release(root):
    if (root / 'HOLD').exists() or (root / 'transition.json').exists():
        raise ValueError('deployment_recovery_pending')
    pointer = root / 'current'
    if not pointer.is_symlink():
        raise ValueError('release_unverified')
    release = pointer.resolve()
    if not re.fullmatch('[0-9a-f]{40}', release.name) or release.parent != (root / 'releases').resolve():
        raise ValueError('release_unverified')
    marker = json.loads((release / 'verified.json').read_text())
    if marker.get('sha') != release.name:
        raise ValueError('release_unverified')
    return release


def main():
    flags = os.O_RDWR | os.O_NOFOLLOW  # installer pre-creates the one stable inode
    fd = os.open(STATE / 'release.lock', flags)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(json.dumps({'status': 'deployment_or_worker_busy'}))
            return 0
        try:
            release = resolve_release(ROOT)
        except (ValueError, OSError):
            print(json.dumps({'status': 'deployment_recovery_pending'}))
            return 2
        os.set_inheritable(fd, True)  # exec keeps lease until the complete hourly task exits
        env = dict(os.environ)
        env['PYTHONPATH'] = str(release / 'source')
        env['PATH'] = str(release / 'venv/bin') + ':/usr/local/bin:/usr/bin:/bin'
        env['X_AUTOPOSTER_STATE'] = str(STATE)
        os.execve(str(release / 'venv/bin/python'),
                  [str(release / 'venv/bin/python'), str(release / 'source/deploy/hourly.py'), *sys.argv[1:]], env)
    finally:
        os.close(fd)


if __name__ == '__main__':
    raise SystemExit(main())
