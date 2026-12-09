"""Write a sanitized deployment observation to the existing private events table."""
import json
import os
from pathlib import Path
import re
import uuid
from datetime import datetime, timezone

STATUS = {'idle', 'debouncing', 'validating', 'waiting_for_worker', 'deployed', 'failed',
          'manual_review_required', 'rolled_back', 'rollback_failed', 'check_failed', 'blocked',
          'interrupted', 'superseded'}
ERRORS = {'github_unavailable', 'credentials_missing', 'download_failed', 'archive_invalid',
          'protected_change', 'verification_failed', 'post_health_failed', 'rollback_failed',
          'interrupted', 'configuration_changed', 'external_release_change',
          'baseline_unverified', 'configuration_invalid', 'worker_state_unknown', 'disk_space_low', 'cleanup_failed'}


def sanitize(value):
    if not isinstance(value, dict) or value.get('version') != 1:
        raise ValueError()
    result = {'version': 1, 'repository': 'lesanderst2of-hash/x-'}
    result['status'] = value.get('status') if value.get('status') in STATUS else 'blocked'
    for key in ('online_sha', 'latest_sha', 'previous_sha'):
        item = value.get(key)
        result[key] = item if isinstance(item, str) and re.fullmatch('[0-9a-f]{40}', item) else None
    for key in ('last_checked_at', 'last_attempted_at', 'last_deployed_at', 'observed_at'):
        try:
            raw = value.get(key)
            when = datetime.fromisoformat(raw.replace('Z', '+00:00'))
            result[key] = when.astimezone(timezone.utc).isoformat() if when.tzinfo else None
        except (AttributeError, TypeError, ValueError):
            result[key] = None
    result['last_error'] = value.get('last_error') if value.get('last_error') in ERRORS else None
    result['rollback'] = value.get('rollback') if value.get('rollback') in ('not_needed', 'succeeded', 'failed') else None
    return result


def main():
    try:
        url = os.environ.get('DATABASE_URL')
        for key in list(os.environ):
            if any(part in key.upper() for part in ('TOKEN', 'SECRET', 'PASSWORD', 'API_KEY', 'DATABASE_URL')):
                os.environ.pop(key)
        if not url:
            return 2
        import psycopg
        value = sanitize(json.loads(Path('/var/lib/xautoposter-deploy/status.json').read_text()))
        with psycopg.connect(url, connect_timeout=8) as conn:
            conn.execute("SET LOCAL statement_timeout='5s'")
            conn.execute('INSERT INTO xautoposter.events(id,created_at,severity,event_type,message) VALUES(%s,%s,%s,%s,%s)',
                         (str(uuid.uuid4()), datetime.now(timezone.utc).isoformat(),
                          'warning' if value['last_error'] else 'info', 'deployment_status', json.dumps(value)))
        return 0
    except Exception:
        return 1  # no DSNs, provider responses or exception prose in journals


if __name__ == '__main__':
    raise SystemExit(main())
