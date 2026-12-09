"""Small local runtime observations; no credentials or supplier health guesses."""
import hashlib
import json
import os
from pathlib import Path
import shutil

from .central_config import credential_state
from .security import sensitive


def observe(control, *, lane, pipeline=None, config_path=None, environ=None, maintenance=None):
    env = os.environ if environ is None else environ
    details = {'component': 'central_executor', 'lane': lane,
               'effective_flags': {'autopost_enabled': env.get('AUTOPOST_ENABLED') == 'true',
                                   'central_jobs_enabled': env.get('CENTRAL_JOBS_ENABLED') == 'true'},
               'credentials': credential_state(env)}
    if lane == 'management':
        try:
            from .util import now_utc
            details['maintenance'] = maintenance.inspect(now_utc()) if maintenance else {'bridge_verified': False}
        except Exception:
            details['maintenance'] = {'bridge_verified': False}
    try:
        details['legacy_paused'] = bool(control.db.paused()['paused'])
    except Exception:
        details['legacy_paused'] = None
    if pipeline is not None:
        details['schedule'] = pipeline.cfg['schedule']
    try:
        configuration = control.config_state()
        details['configuration_version'] = configuration['applied_version']
        raw = Path(config_path).read_bytes() if config_path else None
        disk = json.loads(raw) if raw else None
        details['configuration_file_match'] = bool(disk and disk.get('version') == configuration['applied_version']
            and disk.get('configuration') == configuration['applied'])
        details['configuration_file_hash'] = hashlib.sha256(raw).hexdigest() if raw else None
    except Exception:
        details['configuration_file_match'] = False
    resources = {'cpu_count': os.cpu_count(), 'load_one_minute': None,
                 'memory_available_bytes': None, 'disk_free_bytes': None}
    try:
        resources['load_one_minute'] = round(os.getloadavg()[0], 3)
    except (AttributeError, OSError):
        pass
    try:
        resources['disk_free_bytes'] = shutil.disk_usage(Path(config_path).parent if config_path else Path.cwd()).free
    except OSError:
        pass
    try:
        for line in Path('/proc/meminfo').read_text().splitlines():
            if line.startswith('MemAvailable:'):
                resources['memory_available_bytes'] = int(line.split()[1]) * 1024
    except (OSError, ValueError):
        pass
    details['resources'] = resources
    if sensitive(details):
        return {'component': 'central_executor', 'lane': lane, 'observation': 'unavailable'}
    return details
