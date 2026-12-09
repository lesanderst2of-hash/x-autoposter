"""Optional reuse of the existing worker database account for private status only."""
import json
from pathlib import Path
import subprocess
import uuid


def main():
    try:
        cfg = json.loads(Path('/etc/xautoposter-deploy/settings.json').read_text())
        if cfg.get('publish_status_to_existing_db') is not True:
            return 0
        command = ['systemd-run', '--quiet', '--wait', '--pipe', '--collect',
                   '--unit=x-autoposter-status-' + uuid.uuid4().hex,
                   '--property=User=xautoposter', '--property=Group=xautoposter',
                   '--property=EnvironmentFile=/etc/xautoposter/runtime.env',
                   '--property=ProtectSystem=strict', '--property=ProtectHome=yes',
                   '--property=PrivateTmp=yes', '--property=NoNewPrivileges=yes',
                   '--property=MemoryMax=96M', '--property=CPUQuota=10%',
                   '--property=RuntimeMaxSec=25', '--property=KillMode=control-group',
                   '--property=InaccessiblePaths=/etc/xautoposter',
                   '--setenv=PYTHONDONTWRITEBYTECODE=1',
                   '/opt/xautoposter/.venv/bin/python', '-I',
                   '/usr/local/lib/xautoposter-deploy/status_relay.py']
        result = subprocess.run(command, env={'PATH': '/usr/sbin:/usr/bin:/sbin:/bin'},
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=30, check=False)
        return result.returncode
    except Exception:
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
